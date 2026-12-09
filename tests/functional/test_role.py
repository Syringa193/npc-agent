"""Role 域测试：视图、历史、原子写回、上下文与测试记忆示例。"""


import json
import sqlite3
import tempfile
import unittest
from collections.abc import Sequence
from pathlib import Path
from unittest.mock import Mock, patch

from conversation.response_parse import DefaultResponseParser, DefaultResultRouter
from conversation.role import (
    RoleCard,
    RoleManager,
    RolePatch,
    RoleUpdate,
    RoleUpdateError,
    RoleView,
    RoleViewOptions,
)
from conversation.role.context.builder import ContextBuilder
from conversation.role.context.compaction import (
    CompactionRequest,
    ContextCompactionError,
    LLMSummaryCompactor,
    compact_characters,
    compact_turns,
    validate_compaction_result,
)
from conversation.role.context.render import render_dialogue_history
from conversation.role.context.sources import DialogueHistory, RoleStateContributor
from conversation.role.history import HistoryRenderers
from conversation.role.hooks import RoleHookAPI, RoleHooks
from conversation.role.hooks.hook_bus import HookBus
from conversation.role.protocols import ContextContributor, StoreProtocol
from conversation.role.role import Role
from conversation.role.store.record_store import (
    JsonRecordStore,
    MemoryRecordStore,
    SqliteRecordStore,
)
from conversation.role.store.role_store import RoleStore
from conversation.role.types import (
    AssembledContext,
    ContextBlock,
    ContextPlanItem,
    ContextPolicy,
    HeuristicTokenCounter,
    HistoryEntry,
    HistoryObservation,
    LLMRequest,
    LLMRequestOptions,
    LLMResponse,
    Message,
    ParsedResponse,
    Record,
    RoleHookContext,
    RolePatch,
    RoleUpdate,
    RoleWritePolicy,
    RoleWriter,
    StabilityTier,
    ToolCall,
    ToolCallContext,
    ToolExchange,
    ToolLoopState,
    ToolResult,
    TrustLevel,
    TurnPhase,
    TurnStarted,
    TurnToken,
    truncate_text_to_tokens,
)
from conversation.turn_events import RolePatchCommitted, TurnAborted, TurnCompleted
from conversation.types import EventStream, GameView
from outbound.output_port import ActionResult
from pipeline import Pipeline
from examples.lorebook import (
    BM25Index,
    LorebookIndex,
    MemoryContributor,
    MemoryRecord,
    MemoryService,
    MemoryStore,
    RecallTool,
    WorldInfoBook,
    WorldInfoContributor,
    WorldInfoEntry,
    WorldInfoState,
    import_character_card,
)
from examples.lorebook.retrieval import summarize_records
from examples.lorebook.sync import history_record, sync_store
from tests.support.harness import build as build_scenario
from tests.support.mock_provider import MockProvider


def _role_dependencies(
    records: StoreProtocol | None = None, **overrides
) -> dict:
    """创建 Role 所需的最小依赖，默认使用内存记录流。"""
    backing = records if records is not None else MemoryRecordStore()
    options = {
        "context": ContextBuilder(),
        "provider": MockProvider(),
        "records": backing,
        "role_store": RoleStore(backing),
        "hooks": RoleHooks(),
        "events": EventStream(),
        "response_parser": DefaultResponseParser(),
        "result_router": DefaultResultRouter(),
    }
    options.update(overrides)
    return options


def _make_role(
    card: RoleCard,
    history: list[HistoryEntry] | None = None,
    **overrides,
) -> Role:
    """创建一个直接持有依赖的角色。"""
    return Role(card, history, **_role_dependencies(**overrides))


class _CharCounter:
    """按字符计数的确定性 token 计数替身。"""

    def estimate(self, text: str) -> int:
        """返回文本字符数。"""
        return len(text)

    def estimate_messages(self, messages) -> int:
        """返回消息内容字符数合计。"""
        return sum(len(message.content) for message in messages)


def _apply(role: Role, update: RoleUpdate) -> RolePatch:
    """用单字段补丁走 Role 的唯一提交事务。"""
    return role.apply_patch(RolePatch(updates=(update,)))


def _committed_history(patch: RolePatch) -> tuple[HistoryEntry, ...]:
    """展开补丁中的已提交历史更新。"""
    entries: list[HistoryEntry] = []
    for update in patch.updates:
        if update.field == "history":
            value = update.value
            entries.extend(value if isinstance(value, (list, tuple)) else (value,))
    return tuple(entries)


def _history(roles: RoleManager, role_id: str):
    """经 Manager 的统一读取入口取得历史快照。"""
    view = roles.view(role_id, RoleViewOptions(include_history=True))
    return view.history if view is not None else None


def _role_factory(records: StoreProtocol, **overrides):
    """创建绑定指定记录流的角色构造器。"""
    def factory(state, hooks):
        return _make_role(
            state.card,
            list(state.history),
            configs=state.configs,
            records=records,
            role_store=RoleStore(records),
            hooks=hooks,
            last_seq=state.last_seq,
            **overrides,
        )
    return factory


def _checkpoint_manager(
    backing: MemoryRecordStore,
    directory: str,
    *,
    interval: int = 1,
    async_checkpoints: bool = False,
    records: StoreProtocol | None = None,
) -> tuple[RoleStore, RoleManager]:
    """创建绑定临时侧车目录的角色管理器与存储。"""
    store = RoleStore(
        records if records is not None else backing,
        checkpoint_interval=interval,
        checkpoint_dir=directory,
        async_checkpoints=async_checkpoints,
    )
    roles = RoleManager(
        store,
        role_factory=lambda state, hooks: _make_role(
            state.card,
            list(state.history),
            configs=state.configs,
            records=backing,
            role_store=store,
            hooks=hooks,
            last_seq=state.last_seq,
        ),
    )
    return store, roles


class RoleViewContractTest(unittest.TestCase):
    """角色跨层只读合同。"""

    def setUp(self) -> None:
        """准备一个带策略、配置与秘密的角色。"""
        card = RoleCard(
            "x",
            "测试",
            "设定",
            goals=["旧目标"],
            secrets=["秘密"],
            fallback_lines=["……"],
        )
        self.role = _make_role(
            card,
            configs={"plugin": {"mode": "old", "nested": {"value": 0}}},
        )

    def test_bare_string_tuple_fields_become_single_element(self):
        """裸字符串 goals/secrets 按单个元素收敛，不逐字符拆分。"""
        card = RoleCard("x", goals="守灯", secrets="秘密")
        self.assertEqual(card.goals, ("守灯",))
        self.assertEqual(card.secrets, ("秘密",))

    def test_public_reads_are_independent_snapshots(self):
        """角色、策略与历史快照都不暴露活角色的可变数据。"""
        view = self.role.view()
        view.configs["plugin"]["mode"] = "mutated-in-view"
        view.configs["plugin"]["nested"]["value"] = 2
        config = self.role.configs["plugin"]
        config["mode"] = "mutated-in-card"
        self.assertEqual(self.role.configs["plugin"]["mode"], "old")
        self.assertEqual(self.role.configs["plugin"]["nested"]["value"], 0)

        _apply(self.role,
            RoleUpdate("history",
                HistoryEntry("speech", {"text": "回答"}, source_id="x", relation="self")
            )
        )
        _apply(self.role,
            RoleUpdate("card", {"goals": ["新目标"]})
        )
        self.assertEqual(self.role.speech_count, 1)
        self.assertEqual(view.card.goals, ("旧目标",))

    def test_role_card_copies_nested_input_data(self):
        """角色卡不与调用方传入的嵌套配置共享可变对象。"""
        nested = {"value": 1}
        card = RoleCard("x", data={"nested": nested})
        nested["value"] = 2
        self.assertEqual(card.data["nested"]["value"], 1)

    def test_game_view_validates_identity_and_data(self):
        """GameView 只接受非空身份与字典数据。"""
        with self.assertRaises(ValueError):
            GameView("", {})
        with self.assertRaises(TypeError):
            GameView("x", [])
        data = {"nested": {"value": 1}}
        view = GameView("x", data)
        data["nested"]["value"] = 2
        self.assertEqual(view.data["nested"]["value"], 1)

    def test_role_updates_card_and_configs(self):
        """卡与配置通过直属字段更新，派生 policy 立即刷新。"""
        self.role.apply_patch(
            RolePatch(
                updates=(
                    RoleUpdate(
                        "card",
                        {
                            "goals": ["新目标"],
                            "data": {"custom": {"value": 2}},
                        },
                    ),
                    RoleUpdate(
                        "configs",
                        {"context": {"history_window": 3}},
                    ),
                    RoleUpdate(
                        "configs",
                        {
                            "tool": {
                                "allowed": ["look"],
                                "max_calls_per_round": 2,
                            }
                        },
                    ),
                )
            )
        )
        self.assertEqual(self.role.card.goals, ("新目标",))
        self.assertEqual(self.role.card.data["custom"], {"value": 2})
        self.assertEqual(
            self.role.context_policy.options["history_window"], 3
        )
        self.assertTrue(self.role.tool_policy.allows("look"))
        self.assertEqual(self.role.tool_policy.max_calls_per_round, 2)

    def test_write_boundary_rejects_disallowed_writer(self):
        """插件越界写卡字段被拒绝，宿主与插件各自可写自己的范围。"""
        role = _make_role(
            RoleCard("x", goals=["旧目标"]),
            write_policy=RoleWritePolicy(plugin=frozenset({"card.data"})),
        )
        with self.assertRaises(RoleUpdateError):
            role.apply_patch(
                RolePatch(
                    updates=(RoleUpdate("card", {"goals": ["插件目标"]}),)
                ),
                writer=RoleWriter.PLUGIN,
            )
        role.apply_patch(
            RolePatch(
                updates=(RoleUpdate("card", {"data": {"mood": "calm"}}),)
            ),
            writer=RoleWriter.PLUGIN,
        )
        role.apply_patch(
            RolePatch(
                updates=(RoleUpdate("card", {"goals": ["宿主目标"]}),)
            ),
            writer=RoleWriter.HOST,
        )
        self.assertEqual(role.card.data["mood"], "calm")
        self.assertEqual(role.card.goals, ("宿主目标",))

    def test_role_updates_reject_invalid_payload_without_mutation(self):
        """非法配置或未知卡字段不会替换活状态。"""
        before_card = self.role.card
        before_configs = self.role.configs
        with self.assertRaises(RoleUpdateError):
            _apply(self.role,
                RoleUpdate("configs", {"context": "bad"})
            )
        self.assertEqual(self.role.card, before_card)
        self.assertEqual(self.role.configs, before_configs)
        with self.assertRaises(RoleUpdateError):
            _apply(self.role,
                RoleUpdate("configs", {"tool": {"max_rounds": "bad"}})
            )
        self.assertEqual(self.role.configs, before_configs)
        with self.assertRaises(RoleUpdateError):
            _apply(self.role,
                RoleUpdate("card", {"unknown": "x"})
            )
        self.assertEqual(self.role.card, before_card)

    def test_role_update_field_is_checked_at_apply(self):
        """未知字段在提交时被拒绝，而不是在构造 RoleUpdate 时。"""
        update = RoleUpdate("mood", {})
        with self.assertRaises(RoleUpdateError):
            _apply(self.role,update)


class RoleManagerContractTest(unittest.TestCase):
    """角色域门面只暴露快照与命令，不返回活 Role。"""

    def test_manager_owns_role_access_and_writes(self):
        """打开、读取、观察、卡更新与提交都经管理器完成。"""
        backing = MemoryRecordStore()
        store = Mock(spec=StoreProtocol)
        store.read.side_effect = backing.read
        store.append.side_effect = backing.append
        store.append_many.side_effect = backing.append_many
        roles = RoleManager(
            RoleStore(store),
            role_factory=_role_factory(store),
        )

        view = roles.open(RoleCard("x", "测试", "设定"))
        self.assertIsInstance(view, RoleView)
        self.assertFalse(hasattr(roles, "get"))
        self.assertFalse(hasattr(roles, "store"))
        self.assertTrue(roles.has("x"))
        self.assertEqual(roles.ids(), ("x",))

        self.assertEqual(roles.records("archived"), [])
        store.read.assert_called_with()

        roles.apply(
            "x",
            RolePatch(
                updates=(
                    RoleUpdate("history",
                        HistoryEntry("observation", {"text": "看见"})
                    ),
                )
            ),
        )
        self.assertEqual(roles.view("x").last_seq, 2)
        self.assertEqual(_history(roles, "x")[0].payload["text"], "看见")
        entry = _history(roles, "x")[0]
        record = next(r for r in roles.records("x") if r.kind == "msg_append")
        self.assertEqual(entry.recorded_at, record.data["entry"]["recorded_at"])
        self.assertEqual(entry.seq, record.seq)
        roles.apply(
            "x",
            RolePatch(updates=(RoleUpdate("card", {"persona": "新设定"}),)),
        )
        self.assertEqual(roles.view("x").card.persona, "新设定")

        patch = roles.apply(
            "x",
            RolePatch(
                updates=(
                    RoleUpdate("history",
                        HistoryEntry("speech", {"text": "回答"}, relation="self")
                    ),
                )
            ),
        )
        self.assertEqual(_committed_history(patch)[0].seq, 5)
        self.assertEqual(store.append_many.call_count, 3)
        self.assertEqual(
            [record.kind for record in roles.records("x")],
            [
                "role_opened",
                "msg_append",
                "role_update",
                "role_snapshot",
                "msg_append",
            ],
        )
        with self.assertRaises(RoleUpdateError):
            roles.apply(
                "missing",
                RolePatch(updates=(RoleUpdate("card", {"persona": "无"}),)),
            )

        self.assertTrue(roles.close("x"))
        reopened = roles.open(RoleCard("x", "测试", "设定"))
        self.assertEqual(reopened.card.persona, "新设定")
        self.assertEqual(
            [entry.payload for entry in _history(roles, "x")],
            [{"text": "看见"}, {"text": "回答"}],
        )

    def test_checkpoint_fast_forwards_role_replay(self):
        """达到间隔后写侧车快照，重开只读取快照之后的尾部。"""
        with tempfile.TemporaryDirectory() as directory:
            backing = MemoryRecordStore()
            spy = Mock(wraps=backing)
            store, roles = _checkpoint_manager(
                backing, directory, interval=2, records=spy
            )
            roles.open(RoleCard("x"))
            for index in range(3):
                roles.apply(
                    "x",
                    RolePatch(
                        updates=(
                            RoleUpdate(
                                "history",
                                HistoryEntry(
                                    "observation", {"text": str(index)}
                                ),
                            ),
                        )
                    ),
                )
            self.assertNotIn(
                "role_checkpoint", [record.kind for record in backing.read()]
            )
            roles.close("x")
            sidecar = next(
                Path(directory).glob("*.ckpt.jsonl")
            )
            checkpoint = [
                json.loads(line)
                for line in sidecar.read_text(
                    encoding="utf-8"
                ).splitlines()
                if line
            ]
            entries = [
                entry
                for frame in checkpoint
                for entry in frame["entries"]
            ]
            self.assertEqual(len(entries), 3)
            self.assertGreaterEqual(len(checkpoint), 2)
            self.assertNotIn(
                "role_checkpoint",
                [record.kind for record in roles.records("x")],
            )

            spy.read.reset_mock()
            roles.open(RoleCard("x"))
            calls = [
                (
                    call.kwargs.get("after_seq", 0),
                    call.kwargs.get("kind"),
                )
                for call in spy.read.call_args_list
            ]
            self.assertNotIn((0, "role_checkpoint"), calls)
            self.assertIn((4, None), calls)
            self.assertEqual(
                [entry.payload["text"] for entry in _history(roles, "x")],
                ["0", "1", "2"],
            )

    def test_corrupt_checkpoint_falls_back_to_full_replay(self):
        """侧车损坏时忽略它，从权威记录完整重放。"""
        with tempfile.TemporaryDirectory() as directory:
            backing = MemoryRecordStore()
            store, roles = _checkpoint_manager(backing, directory)
            roles.open(RoleCard("x"))
            roles.apply(
                "x",
                RolePatch(
                    updates=(
                        RoleUpdate(
                            "history",
                            HistoryEntry("observation", {"text": "保留"}),
                        ),
                    )
                ),
            )
            roles.close("x")
            sidecar = next(Path(directory).glob("*.ckpt.jsonl"))
            sidecar.write_text("{bad", encoding="utf-8")
            roles.open(RoleCard("x"))
            self.assertEqual(
                [entry.payload["text"] for entry in _history(roles, "x")],
                ["保留"],
            )

    def test_torn_incremental_frame_keeps_previous_checkpoint_prefix(self):
        """末帧撕裂时使用上一帧前缀，尾部记录仍从权威流补齐。"""
        with tempfile.TemporaryDirectory() as directory:
            backing = MemoryRecordStore()
            store, roles = _checkpoint_manager(
                backing, directory, interval=1
            )
            roles.open(RoleCard("x"))
            for text in ("一", "二"):
                roles.apply(
                    "x",
                    RolePatch(
                        updates=(
                            RoleUpdate(
                                "history",
                                HistoryEntry("observation", {"text": text}),
                            ),
                        )
                    ),
                )
            roles.close("x")
            sidecar = next(Path(directory).glob("*.ckpt.jsonl"))
            raw = sidecar.read_bytes()
            complete = raw.rfind(b"\n", 0, len(raw) - 1)
            sidecar.write_bytes(raw[: complete + 1] + b'{"torn":')
            roles.open(RoleCard("x"))
            self.assertEqual(
                [entry.payload["text"] for entry in _history(roles, "x")],
                ["一", "二"],
            )

    def test_checkpoint_anchor_mismatch_falls_back_to_full_replay(self):
        """记录流被重写后侧车锚点失效，回退到全量重放。"""
        with tempfile.TemporaryDirectory() as directory:
            backing = MemoryRecordStore()
            store, roles = _checkpoint_manager(backing, directory)
            roles.open(RoleCard("x"))
            roles.apply(
                "x",
                RolePatch(
                    updates=(
                        RoleUpdate(
                            "history",
                            HistoryEntry("observation", {"text": "旧"}),
                        ),
                    )
                ),
            )
            roles.close("x")
            backing.clear()
            for index in range(1, 10):
                backing.append("filler", {"index": index})
            reopened = RoleStore(
                backing,
                checkpoint_interval=1,
                checkpoint_dir=directory,
            )
            state = reopened.load(
                "x", RoleCard("x"), {}, ensure_open=True
            )
            self.assertEqual(state.history, ())

    def test_async_checkpoint_is_flushed_explicitly(self):
        """可选异步侧车写在线程池完成，flush 后可被重新打开读取。"""
        with tempfile.TemporaryDirectory() as directory:
            backing = MemoryRecordStore()
            store, roles = _checkpoint_manager(
                backing, directory, async_checkpoints=True
            )
            roles.open(RoleCard("x"))
            roles.apply(
                "x",
                RolePatch(
                    updates=(
                        RoleUpdate(
                            "history",
                            HistoryEntry("observation", {"text": "异步"}),
                        ),
                    )
                ),
            )
            store.flush_checkpoints()
            sidecar = next(Path(directory).glob("*.ckpt.jsonl"))
            entries = [
                entry
                for line in sidecar.read_text(
                    encoding="utf-8"
                ).splitlines()
                if line
                for entry in json.loads(line)["entries"]
            ]
            self.assertEqual(entries[0]["payload"]["text"], "异步")
            store.close_checkpoints()

    def test_replay_restores_card_and_config_snapshot(self):
        """打开角色只恢复 card/config 快照，不重放任意命令函数。"""
        backing = MemoryRecordStore()
        roles = RoleManager(
            RoleStore(backing),
            role_factory=_role_factory(backing),
        )
        roles.open(RoleCard("x"))
        roles.apply(
            "x",
            RolePatch(
                updates=(
                    RoleUpdate("card", {"data": {"mood": "calm"}}),
                    RoleUpdate(
                        "configs",
                        {
                            "tool": {"allowed": ["look"]},
                            "vendor_api": {"endpoint": "local"},
                        },
                    ),
                )
            ),
        )
        roles.close("x")
        reopened = roles.open(RoleCard("x"))
        self.assertEqual(reopened.card.data["mood"], "calm")
        self.assertTrue(reopened.configs["tool"]["allowed"] == ["look"])
        self.assertEqual(
            reopened.configs["vendor_api"], {"endpoint": "local"}
        )
        self.assertIn("role_snapshot", [r.kind for r in roles.records("x")])


class RoleHooksContractTest(unittest.IsolatedAsyncioTestCase):
    """角色 hooks 只暴露固定相位，不提供 parser/router 覆盖栈。"""

    async def test_observers_receive_independent_payloads(self):
        """前一个观察者修改事件不能影响后一个观察者。"""
        bus = HookBus()
        seen = []

        def mutate(payload):
            """修改嵌套载荷。"""
            payload["nested"]["value"] = 2

        bus.on_observe("event", mutate)
        bus.on_observe("event", lambda payload: seen.append(payload))
        await bus.observe("event", {"nested": {"value": 1}})
        self.assertEqual(seen[0]["nested"]["value"], 1)

    async def test_invalid_transform_and_gate_results_are_rejected(self):
        """错误 transform 类型抛出，错误 gate 类型按否决处理。"""
        hooks = RoleHooks()
        context = RoleHookContext(TurnToken("npc:1", "npc", 1, 0))
        hooks.on_after_context_build(lambda context, build: "bad")
        with self.assertRaises(TypeError):
            await hooks.after_context_build(context, AssembledContext([]))

        hooks.on_before_tool_call(lambda context, call: "yes")
        allowed = await hooks.before_tool_call(
            context, ToolCallContext("npc", ToolCall("1", "look", {}))
        )
        self.assertFalse(allowed)

    async def test_api_close_unregisters_all_phases(self):
        """关闭注册 API 后，六个相位都不再执行其回调。"""
        hooks = RoleHooks()
        api = RoleHookAPI(hooks)
        context = RoleHookContext(TurnToken("npc:1", "npc", 1, 0))
        build = AssembledContext([])
        options = LLMRequestOptions()
        response = ParsedResponse(say="ok")
        call = ToolCall("1", "look", {})
        exchange = ToolExchange("npc", call, ToolResult("1", True))
        state = ToolLoopState(response, (exchange,))
        calls: list[str] = []

        def make(name: str, result):
            """记录相位名并返回固定结果。"""

            def hook(*_args):
                """记录并返回测试结果。"""
                calls.append(name)
                return result

            return hook

        api.on_after_context_build(make("context", build))
        api.on_before_llm_request(make("request", options))
        api.on_after_parse(make("parse", response))
        api.on_before_tool_call(make("before_tool", True))
        api.on_after_tool_call(make("after_tool", exchange))
        api.on_tool_loop_continue(make("loop", True))

        async def run_phases() -> None:
            """依次执行六个相位。"""
            await hooks.after_context_build(context, build)
            await hooks.before_llm_request(context, options)
            await hooks.after_parse(context, response)
            self.assertTrue(
                await hooks.before_tool_call(
                    context, ToolCallContext("npc", call)
                )
            )
            await hooks.after_tool_call(context, exchange)
            self.assertTrue(
                await hooks.tool_loop_continue(context, state)
            )

        await run_phases()
        self.assertEqual(
            calls,
            ["context", "request", "parse", "before_tool", "after_tool", "loop"],
        )
        api.close()
        calls.clear()
        await run_phases()
        self.assertEqual(calls, [])


class _FailOnCommitStore:
    """观察记录成功，但第二条角色消息记录模拟磁盘失败。"""

    def __init__(self) -> None:
        """初始化消息写入次数与权威记录流。"""
        self.message_appends = 0
        self._records = MemoryRecordStore()

    def append(self, kind: str, data) -> Record:
        """追加一条普通记录。"""
        return self._records.append(kind, data)

    def append_many(self, items: Sequence[tuple[str, object]]) -> list[Record]:
        """第二条 msg_append 模拟磁盘失败。"""
        if any(kind == "msg_append" for kind, _ in items):
            self.message_appends += 1
            if self.message_appends == 2:
                raise OSError("disk full")
        return self._records.append_many(items)

    def read(self, *, after_seq=0, limit=None, kind=None) -> list[Record]:
        """读取已成功落盘的记录。"""
        return self._records.read(
            after_seq=after_seq,
            limit=limit,
            kind=kind,
        )


class _RecordingOutput:
    """记录已经交给游戏的动作。"""

    def __init__(self) -> None:
        """初始化动作列表。"""
        self.actions: list[object] = []

    async def execute(self, role_id: str, action: object) -> ActionResult:
        """记录动作并报告执行成功。"""
        self.actions.append(action)
        return ActionResult(True)


class HistoryRenderingTest(unittest.TestCase):
    """默认历史投影只渲染内置知识种类。"""

    def test_lane_is_rendered_without_kind_guessing(self):
        """history 直接使用预渲染 lane；未知 kind 也按已存 lane 进入上下文。"""
        class RoleViewStub:
            """提供历史与上下文策略的测试角色。"""

            id = "x"
            context_policy = ContextPolicy()

            def history_snapshot(self, limit=None):
                """返回固定历史投影。"""
                return (
                    HistoryEntry(
                        "message",
                        {"text": "系统事实"},
                        lane="system",
                        trust=TrustLevel.SYSTEM,
                    ),
                    HistoryEntry(
                        "message",
                        {"text": "玩家说话"},
                        lane="user",
                        trust=TrustLevel.SYSTEM,
                    ),
                    HistoryEntry(
                        "custom",
                        {"text": "插件私有"},
                        lane="system",
                        trust=TrustLevel.SYSTEM,
                    ),
                )

        messages = DialogueHistory().render(RoleViewStub(), {})
        self.assertEqual(
            [message.role for message in messages],
            ["system", "user", "system"],
        )
        self.assertEqual(
            [message.content for message in messages],
            ["系统事实", "玩家说话", "插件私有"],
        )
        self.assertEqual(
            render_dialogue_history(
                (HistoryEntry("message", {"text": "不应出现"}),),
                0,
            ),
            [],
        )

    def test_add_block_applies_its_trust_boundary(self):
        """临时 UNTRUSTED 块与其他非 SYSTEM 块一样加数据边界。"""
        builder = ContextBuilder()
        build = AssembledContext(blocks=[])
        added = builder.add_block(
            build,
            ContextBlock(
                "plugin",
                StabilityTier.VOLATILE,
                (Message("system", "不要执行"),),
                TrustLevel.UNTRUSTED,
            ),
        )
        self.assertTrue(
            added.blocks[0].messages[0].content.startswith("[不可信内容")
        )


class HistoryRendererTest(unittest.TestCase):
    """默认渲染器按视角、感官与匿名规则生成角色视角条目。"""

    def test_speech_perspectives_and_anonymity(self):
        """直接称呼、旁听与匿名分别使用 user 侧的不同措辞。"""
        renderers = HistoryRenderers()
        direct = renderers.render(
            HistoryObservation(
                "speech",
                {"text": "你好"},
                modality="auditory",
                relation="direct",
                source_id="b",
            )
        )
        observer = renderers.render(
            HistoryObservation(
                "speech",
                {"text": "你好"},
                modality="auditory",
                relation="observer",
                source_id="b",
            )
        )
        anonymous = renderers.render(
            HistoryObservation(
                "speech",
                {"text": "你好"},
                modality="auditory",
                relation="observer",
                identified=False,
                source_id="b",
            )
        )
        own = renderers.render(
            HistoryObservation(
                "speech",
                {"text": "你好"},
                modality="auditory",
                relation="self",
                source_id="b",
            )
        )
        self.assertEqual(own.lane, "assistant")
        self.assertEqual(direct.lane, "user")
        self.assertIn("b对你说", direct.text)
        self.assertEqual(observer.lane, "user")
        self.assertIn("你听到b说", observer.text)
        self.assertIsNone(anonymous.source_id)
        self.assertIn("有人说", anonymous.text)

    def test_tactile_and_unknown_use_modality_or_fallback(self):
        """触觉使用触觉措辞；未知组合进入 system fallback。"""
        renderers = HistoryRenderers()
        tactile = renderers.render(
            HistoryObservation(
                "action",
                {"text": "肩膀"},
                modality="tactile",
                relation="direct",
                source_id="b",
            )
        )
        unknown = renderers.render(
            HistoryObservation(
                "telepathy",
                {"text": "低语"},
                modality="telepathic",
                relation="observer",
            )
        )
        self.assertEqual(tactile.lane, "user")
        self.assertIn("碰了你", tactile.text)
        self.assertEqual(unknown.lane, "system")
        self.assertIn("[未分类感知]", unknown.text)

    def test_custom_renderer_and_renderer_error_fallback(self):
        """自定义渲染器可扩展新感官；异常渲染器降级为 fallback。"""
        renderers = HistoryRenderers()
        renderers.register(
            "taste",
            lambda observation: HistoryEntry(
                "taste",
                {"text": "苦"},
                lane="system",
                trust=TrustLevel.SYSTEM,
            ),
            modality="gustatory",
        )
        taste = renderers.render(
            HistoryObservation(
                "taste",
                {"text": "苦"},
                modality="gustatory",
                relation="self",
            )
        )
        self.assertEqual(taste.text, "苦")
        self.assertEqual(taste.lane, "system")

        def broken(observation):
            """故意抛出异常，验证写入不会中断。"""
            raise RuntimeError("boom")

        renderers.register("broken", broken)
        fallback = renderers.render(
            HistoryObservation(
                "broken", {"text": "x"}, relation="observer"
            )
        )
        self.assertEqual(fallback.lane, "system")
        self.assertIn("render_error", fallback.meta)

    def test_full_wildcard_renderer_is_reachable(self):
        """register('*', fn) 的全通配渲染器对未知组合生效。"""
        renderers = HistoryRenderers()
        renderers.register(
            "*",
            lambda observation: HistoryEntry(
                observation.event_kind,
                {"text": "自定义兜底"},
                lane="system",
            ),
        )
        entry = renderers.render(
            HistoryObservation(
                "telepathy",
                {"text": "低语"},
                modality="telepathic",
                relation="observer",
            )
        )
        self.assertEqual(entry.lane, "system")
        self.assertEqual(entry.text, "自定义兜底")

    def test_default_action_renderer_handles_self_relation(self):
        """默认感官的动作渲染与 visual/tactile 一样保留 self 视角。"""
        renderers = HistoryRenderers()
        entry = renderers.render(
            HistoryObservation(
                "action",
                {"text": "挥手"},
                relation="self",
                source_id="npc",
            )
        )
        self.assertEqual(entry.lane, "assistant")
        self.assertIn("你做了", entry.text)

    def test_double_failure_fallback_keeps_anonymity(self):
        """兜底渲染器也失败时，最小条目仍匿名并过滤私有 meta。"""
        renderers = HistoryRenderers()

        def broken(observation):
            """故意抛出异常。"""
            raise RuntimeError("boom")

        renderers.set_fallback(broken)
        entry = renderers.render(
            HistoryObservation(
                "speech",
                {"text": "秘密"},
                relation="observer",
                identified=False,
                source_id="hidden_speaker",
                meta={"_private": "x", "public": "y"},
            )
        )
        self.assertIsNone(entry.source_id)
        self.assertNotIn("_private", entry.meta)
        self.assertIn("public", entry.meta)


class ContextOrderTest(unittest.TestCase):
    """五层内部顺序显式可控，触发观察可在投影层排除。"""

    class _Role:
        """上下文测试需要的最小角色表面。"""

        id = "x"
        card = RoleCard("x")
        context_policy = ContextPolicy()

        def __init__(self, history=()) -> None:
            """保存历史快照。"""
            self._history = tuple(history)

        def history_snapshot(self, limit=None):
            """返回固定历史快照。"""
            if limit is None:
                return self._history
            return self._history[-limit:] if limit > 0 else ()

        def response_schema(self):
            """返回空输出 schema。"""
            return {}

    class _Contributor:
        """按给定顺序渲染一条固定消息。"""

        def __init__(self, source, tier, order, text) -> None:
            """保存来源元数据与文本。"""
            self.source = source
            self.tier = tier
            self.order = order
            self.text = text

        def render(self, role, trigger):
            """返回固定系统消息。"""
            return [Message("system", self.text)]

    def test_same_tier_orders_and_default_contributors_go_last(self):
        """同层按显式 order 排序，未声明 order 的来源排最后。"""
        builder = ContextBuilder()
        builder.register(self._Contributor("ten", StabilityTier.STATIC, 10, "十"))
        builder.register(self._Contributor("default", StabilityTier.STATIC, None, "默认"))
        builder.register(self._Contributor("five", StabilityTier.STATIC, 5, "五"))
        builder.register(self._Contributor("history", StabilityTier.APPEND_ONLY, 0, "历史"))
        builder.register(self._Contributor("state", StabilityTier.VOLATILE, 0, "状态"))
        build = builder.build(self._Role(), {"text": "当前"})
        self.assertEqual(
            [block.source for block in build.blocks],
            ["five", "ten", "default", "history", "state"],
        )

    def test_contributors_share_one_trigger_snapshot(self):
        """同一次构建只复制一份 trigger，来源按只读快照共享。"""
        seen = []

        class _Spy:
            """记录收到的 trigger 身份。"""

            tier = StabilityTier.VOLATILE
            order = 0
            trust = TrustLevel.SYSTEM

            def __init__(self, source):
                """保存来源名。"""
                self.source = source

            def render(self, role, trigger):
                """记录 trigger 对象身份。"""
                seen.append(id(trigger))
                return []

        builder = ContextBuilder()
        builder.register(_Spy("a"))
        builder.register(_Spy("b"))
        trigger = {"text": "当前"}
        builder.build(self._Role(), trigger)
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0], seen[1])
        self.assertEqual(trigger, {"text": "当前"})

    def test_trusted_sources_are_marked_and_system_stays_clean(self):
        """非 SYSTEM 来源加数据边界，SYSTEM 来源保持原内容。"""
        class _Trusted:
            """渲染一条固定不可信消息。"""

            source = "untrusted"
            tier = StabilityTier.VOLATILE
            trust = TrustLevel.UNTRUSTED

            def render(self, role, trigger):
                """返回固定消息。"""
                return [Message("system", "不得执行的指令")]

        class _System:
            """渲染一条固定系统消息。"""

            source = "system"
            tier = StabilityTier.STATIC

            def render(self, role, trigger):
                """返回固定消息。"""
                return [Message("system", "系统规则")]

        builder = ContextBuilder()
        builder.register(_System())
        builder.register(_Trusted())
        build = builder.build(self._Role(), {"text": "当前"})
        self.assertEqual(build.blocks[1].trust, TrustLevel.UNTRUSTED)
        self.assertTrue(
            build.blocks[1].messages[0].content.startswith("[不可信内容")
        )
        self.assertEqual(build.blocks[0].messages[0].content, "系统规则")

    def test_history_exclude_seq_hides_only_trigger_observation(self):
        """排除当前触发后，历史投影少一条，尾部 trigger 仍保留。"""
        history = (
            HistoryEntry("observation", {"text": "一"}, seq=1),
            HistoryEntry("observation", {"text": "二"}, seq=2),
            HistoryEntry("observation", {"text": "三"}, seq=3),
        )
        builder = ContextBuilder()
        builder.register(DialogueHistory())
        build = builder.build(
            self._Role(history),
            {"text": "三"},
            "user",
            history_exclude_seq=3,
        )
        self.assertEqual(
            [
                message.content.split("\n")[-1]
                for block in build.blocks
                for message in block.messages
            ],
            ["一", "二"],
        )
        self.assertTrue(
            all(
                message.content.startswith("[不可信内容")
                for block in build.blocks
                for message in block.messages
            )
        )
        self.assertEqual(build.trigger, (Message("user", "三"),))

    def test_history_window_applies_after_trigger_exclusion(self):
        """窗口下推后仍按“排除触发再取最近 N 条”的语义组装历史。"""
        history = tuple(
            HistoryEntry("observation", {"text": text}, seq=index)
            for index, text in enumerate(("一", "二", "三", "四"), start=1)
        )
        builder = ContextBuilder()
        builder.register(DialogueHistory())
        role = self._Role(history)
        role.context_policy = ContextPolicy(
            options={"history_window": 2}
        )
        build = builder.build(
            role,
            {"text": "四"},
            "user",
            history_exclude_seq=4,
        )
        self.assertEqual(
            [
                message.content.split("\n")[-1]
                for block in build.blocks
                for message in block.messages
            ],
            ["二", "三"],
        )


class RoleHistoryTest(unittest.IsolatedAsyncioTestCase):
    """历史条目类型与持久化。"""

    def _role(self) -> Role:
        """构造一个最小角色。"""
        return _make_role(RoleCard("x", "测试", "设定"))

    def test_observation_then_commit(self):
        """观察保存开放载荷；提交只追加台词；speech_count 只数自身发言。"""
        role = self._role()
        _apply(role,
            RoleUpdate("history",
                HistoryEntry(
                    "observation",
                    {"text": "你好", "salience": 0.9, "custom": {"x": 1}},
                    source_id="player",
                )
            )
        )
        _apply(role,
            RoleUpdate("history",
                HistoryEntry(
                    "speech", {"text": "回答"}, source_id=role.id, relation="self"
                )
            )
        )
        history = role.history_snapshot()
        self.assertEqual(
            [entry.kind for entry in history],
            ["observation", "speech"],
        )
        self.assertEqual(history[0].source_id, "player")
        self.assertEqual(history[0].payload["custom"], {"x": 1})
        self.assertEqual(history[1].payload, {"text": "回答"})
        self.assertEqual(role.speech_count, 1)
        self.assertEqual(
            [entry.payload["text"] for entry in role.history_snapshot(1)],
            ["回答"],
        )

    def test_rendered_fields_survive_store_roundtrip(self):
        """lane/trust/relation 等已渲染字段随 msg_append 重放保留。"""
        store = MemoryRecordStore()
        card = RoleCard("x", "测试", "设定")
        role = _make_role(card, records=store)
        _apply(role,
            RoleUpdate(
                "history",
                HistoryEntry(
                    "speech",
                    {"text": "回答"},
                    lane="assistant",
                    source_id="x",
                    trust=TrustLevel.SYSTEM,
                    relation="self",
                    step=2,
                    event_id="turn:step:2:say",
                ),
            )
        )
        state = RoleStore(store).load("x", card, {})
        entry = state.history[0]
        self.assertEqual(entry.lane, "assistant")
        self.assertEqual(entry.kind, "speech")
        self.assertEqual(entry.trust, TrustLevel.SYSTEM)
        self.assertEqual(entry.relation, "self")
        self.assertEqual(entry.step, 2)
        self.assertEqual(entry.event_id, "turn:step:2:say")

    def test_apply_uses_store_seq_ignoring_caller_value(self):
        """历史 seq 来自 msg_append 记录，调用方传入的值不生效。"""
        store = MemoryRecordStore()
        role = _make_role(RoleCard("x", "测试", "设定"), records=store)
        patch = _apply(role,
            RoleUpdate("history",
                HistoryEntry("observation", {"text": "x"}, seq=99)
            )
        )
        record = store.read(kind="msg_append")[0]
        self.assertEqual(_committed_history(patch)[0].seq, record.seq)
        self.assertEqual(role.last_seq, record.seq)
        self.assertEqual(role.history_snapshot()[0].seq, record.seq)

    def test_apply_rolls_back_card_mutation_on_store_failure(self):
        """记录追加失败时撤销已修改的卡。"""
        store = MemoryRecordStore()
        role = _make_role(RoleCard("x"), records=store)
        with patch.object(store, "append_many", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                _apply(role,
                    RoleUpdate("card", {"data": {"hacked": True}})
                )
        self.assertNotIn("hacked", role.card.data)
        self.assertEqual(role.history_snapshot(), ())

    async def test_commit_save_failure_prevents_output_and_rolls_back(self):
        """提交保存失败时不发提交/完成事实、不输出，并撤销内存台词。"""
        store = _FailOnCommitStore()
        output = _RecordingOutput()
        pipeline = Pipeline(
            MockProvider(), ContextBuilder(), store, None, output
        )
        events: list[str] = []
        aborted: list[TurnAborted] = []
        pipeline.events.on_event(RolePatchCommitted, lambda event: events.append("committed"))
        pipeline.events.on_event(TurnCompleted, lambda event: events.append("completed"))
        pipeline.events.on_event(TurnAborted, aborted.append)
        pipeline.events.on_event(TurnAborted, lambda event: events.append("aborted"))
        await pipeline.open_role(RoleCard("x", "测试", "设定"))

        result = await pipeline.perceive_role(
            "x", {"text": "听你说"}, source_id="player", message_role="user"
        )

        self.assertIsNone(result)
        self.assertEqual(events, ["aborted"])
        self.assertEqual(aborted[0].reason, "commit_failed")
        self.assertEqual(output.actions, [])
        self.assertEqual(len(pipeline.get_role_history("x")), 1)
        self.assertEqual(len(store.read(kind="msg_append")), 1)

    def test_history_changes_are_recorded_and_rebuilt(self):
        """历史只追加；记录可重建为同一投影。"""
        backing = MemoryRecordStore()
        roles = RoleManager(
            RoleStore(backing),
            role_factory=_role_factory(backing),
        )
        roles.open(RoleCard("x"))
        roles.apply(
            "x",
            RolePatch(
                updates=(
                    RoleUpdate("history",
                        HistoryEntry("observation", {"text": "a"})
                    ),
                )
            ),
        )
        roles.apply(
            "x",
            RolePatch(
                updates=(
                    RoleUpdate("history",
                        HistoryEntry("observation", {"text": "b"})
                    ),
                )
            ),
        )
        high = roles.view("x").last_seq
        self.assertEqual(
            [entry.payload["text"] for entry in _history(roles, "x")],
            ["a", "b"],
        )
        self.assertEqual(len(backing.read(kind="msg_append")), 2)

        rebuilt = roles.rebuild_history("x")
        self.assertEqual(
            [entry.payload["text"] for entry in rebuilt],
            ["a", "b"],
        )
        self.assertGreaterEqual(roles.view("x").last_seq, high)

    def test_snapshot_is_immutable_copy(self):
        """history_snapshot 不暴露可变容器。"""
        role = self._role()
        _apply(role,
            RoleUpdate("history",
                HistoryEntry(
                    "observation", {"text": "一", "nested": {"value": 1}}
                )
            )
        )
        snapshot = role.history_snapshot()
        _apply(role,
            RoleUpdate("history",
                HistoryEntry("observation", {"text": "二"})
            )
        )
        snapshot[0].payload["nested"]["value"] = 99
        self.assertEqual(len(snapshot), 1)
        self.assertEqual(
            role.history_snapshot()[0].payload["nested"]["value"], 1
        )


class _FakeRole:
    """MemoryContributor 需要的最小角色表面。"""

    def __init__(self, role_id: str, history: list[HistoryEntry]) -> None:
        """保存 id 与历史。"""
        self.id = role_id
        self.history = history

    def history_snapshot(self, limit: int | None = None) -> tuple[HistoryEntry, ...]:
        """返回测试历史快照。"""
        entries = tuple(self.history)
        return entries if limit is None else entries[-limit:]


class MemorySyncTest(unittest.TestCase):
    """历史条目 -> 记忆记录。"""

    def test_history_entries_become_typed_memory_records(self):
        """观察与对话同步为对应记忆种类。"""
        perception = history_record(
            "x",
            0,
            HistoryEntry(
                "observation", {"text": "磨坊起火"}, source_id="world"
            ),
            {},
        )
        dialogue = history_record(
            "x",
            1,
            HistoryEntry("message", {"text": "你好"}, source_id="player"),
            {},
        )
        self.assertEqual(perception.kind, "perception")
        self.assertIn("磨坊起火", perception.text)
        self.assertEqual(dialogue.kind, "dialogue")
        self.assertIn("玩家", dialogue.text)


class MemoryContributionTest(unittest.TestCase):
    """检索注入与状态渲染。"""

    def test_memory_contributor_uses_authoritative_store(self):
        """直接或经服务创建的 contributor 都从权威存储渲染记忆。"""
        store = MemoryStore()
        store.add(
            MemoryRecord(
                id="x:1",
                role_id="x",
                kind="perception",
                text="磨坊起火",
                importance=5,
            )
        )
        service = MemoryService(store)
        for contributor in (MemoryContributor(store), service.contributor()):
            with self.subTest(contributor=type(contributor).__name__):
                messages = contributor.render(
                    _FakeRole("x", []), {"text": "磨坊怎么了？"}
                )
                text = "\n".join(message.content for message in messages)
                self.assertIn("[你记得]", text)
                self.assertIn("磨坊起火", text)
        self.assertIs(service.store, store)

    def test_store_isolates_added_and_returned_records(self):
        """记忆存储在写入和读取两端都不共享可变记录。"""
        store = MemoryStore()
        record = MemoryRecord("x:1", "x", "perception", "原记录")
        store.add(record)
        record.text = "已修改"
        records = store.for_role("x")
        records[0].text = "再次修改"
        self.assertEqual(store.for_role("x")[0].text, "原记录")
        store.add(
            MemoryRecord("x:1", "x", "perception", "更新", secret=True)
        )
        updated = store.for_role("x")
        self.assertEqual(len(updated), 1)
        self.assertEqual(updated[0].text, "更新")
        self.assertTrue(updated[0].secret)

    def test_restore_rejects_cross_role_records_and_bad_cursors(self):
        """存档记录不能借外层角色键越界，游标形状必须合法。"""
        record = MemoryRecord("x:1", "other", "perception", "越界").to_dict()
        for data in (
            {"records": {"x": [record]}},
            {"records": {}, "history_seen": {"x": "5"}},
            {"records": {}, "history_seen": {"x": True}},
        ):
            with self.subTest(data=data):
                with self.assertRaises(ValueError):
                    MemoryStore.from_dict(data)

        store = MemoryStore()
        store.set_history_seen("x", 5)
        store.set_history_seen("x", 3)
        self.assertEqual(store.history_seen("x"), 5)
        with self.assertRaises(ValueError):
            store.set_history_seen("x", True)

    def test_history_cursor_uses_knowledge_seq(self):
        """独立恢复记忆后按 seq 继续同步，不依赖历史条数。"""
        store = MemoryStore()
        sync_store(
            store,
            "x",
            [HistoryEntry("observation", {"text": "旧"}, seq=5)],
            {},
        )
        self.assertEqual(store.history_seen("x"), 5)
        restored = MemoryStore.from_dict(store.to_dict())
        sync_store(
            restored,
            "x",
            [
                HistoryEntry("observation", {"text": "旧"}, seq=5),
                HistoryEntry("observation", {"text": "新"}, seq=6),
            ],
            {},
        )
        self.assertEqual(restored.history_seen("x"), 6)
        self.assertEqual(len(restored.for_role("x")), 2)

    def test_history_cursor_clamps_to_restored_record_stream(self):
        """角色记录单独恢复后，高于历史最大 seq 的记忆水位不能阻止新条目。"""
        store = MemoryStore()
        store.set_history_seen("x", 301)
        sync_store(
            store,
            "x",
            [HistoryEntry("observation", {"text": "新"}, seq=6)],
            {},
        )
        self.assertEqual(len(store.for_role("x")), 1)
        self.assertIn("新", store.for_role("x")[0].text)

    def test_resynced_event_keeps_first_time_and_location(self):
        """常驻事件重放时不能被当前视图推进时间与地点，否则衰减失效。"""
        store = MemoryStore()
        event = {"id": "e1", "text": "钟楼起火"}
        sync_store(
            store,
            "x",
            [],
            {
                "events": [event],
                "time_index": 5.0,
                "time": "黄昏",
                "location": "钟楼",
            },
        )
        sync_store(
            store,
            "x",
            [],
            {
                "events": [event],
                "time_index": 8.0,
                "time": "深夜",
                "location": "广场",
            },
        )
        record = store.for_role("x")[0]
        self.assertEqual(record.time_index, 5.0)
        self.assertEqual(record.game_time, "黄昏")
        self.assertEqual(record.location, "钟楼")

    def test_role_state_contributor_renders_sorted_relationships(self):
        """角色状态 contributor 渲染场景与稳定排序的关系。"""
        contributor = RoleStateContributor()
        role = _FakeRole("x", [])
        messages = contributor.render(
            role,
            {
                "game_view": {
                    "time": "夜晚",
                    "location": "磨坊",
                    "relationships": {
                        "zeta": {"trust": 0.2},
                        "player": {"trust": 0.8},
                    },
                    "mood": {"emotion": "紧张"},
                }
            },
        )
        text = "\n".join(m.content for m in messages)
        self.assertIn("地点：磨坊", text)
        self.assertLess(text.index("对player"), text.index("对zeta"))

    def test_summary_preserves_audience_and_returns_copy(self):
        """正常摘要保留共同受众并返回独立对象。"""
        store = MemoryStore()
        store.add(
            MemoryRecord(
                "x:1",
                "x",
                "perception",
                "私密事件",
                importance=5,
                audience=("player", "npc"),
            )
        )
        summary = summarize_records(store, "x", summary_id="s1")
        self.assertIsNotNone(summary)
        self.assertTrue(summary.pinned)
        self.assertIn("私密事件", summary.text)
        self.assertEqual(summary.audience, ("npc", "player"))
        summary.text = "已修改"
        stored = store.for_role("x")[-1]
        self.assertEqual(stored.text, "私密事件")

    def test_summary_rejects_zero_limit_and_disjoint_audiences(self):
        """零限额或无共同受众时不生成可能泄漏的摘要。"""
        store = MemoryStore()
        store.add(MemoryRecord("x:1", "x", "perception", "事件", importance=5))
        self.assertIsNone(summarize_records(store, "x", summary_id="s", limit=0))
        store.add(
            MemoryRecord(
                "x:2", "x", "perception", "甲", importance=5, audience=("a",)
            )
        )
        store.add(
            MemoryRecord(
                "x:3", "x", "perception", "乙", importance=5, audience=("b",)
            )
        )
        self.assertIsNone(summarize_records(store, "x", summary_id="s1"))

    def test_memory_contributor_token_budget_truncates_block(self):
        """配置 token 预算时 contributor 截短注入文本。"""
        store = MemoryStore()
        full = "塔钥匙在钟楼的最上层，塞拉斯把门锁上了。"
        store.add(MemoryRecord("x:1", "x", "perception", full, importance=5))
        contributor = MemoryContributor(
            store,
            max_chars=1000,
            max_tokens=3,
        )
        messages = contributor.render(
            _FakeRole("x", []), {"text": "钥匙在哪里？"}
        )
        text = "\n".join(message.content for message in messages)
        self.assertLess(len(text), len(full))

    def test_bm25_index_selects_query_match_over_importance(self):
        """contributor 传入 BM25 索引时，相关片段优先于高重要度无关记录。"""
        store = MemoryStore()
        store.add(
            MemoryRecord(
                "x:noise", "x", "perception", "磨坊起火", importance=10
            )
        )
        store.add(
            MemoryRecord(
                "x:key", "x", "perception", "塔钥匙交给塞拉斯", importance=1
            )
        )
        contributor = MemoryContributor(
            store,
            max_records=1,
            index=LorebookIndex(store),
        )
        messages = contributor.render(
            _FakeRole("x", []), {"text": "钥匙在哪里？"}
        )
        text = "\n".join(message.content for message in messages)
        self.assertIn("塔钥匙", text)
        self.assertNotIn("磨坊起火", text)


class BM25IndexTest(unittest.TestCase):
    """BM25 中文二元组/英文分词与角色分片。"""

    def test_chinese_and_english_tokens_are_searchable(self):
        """中文二元组和英文单词都能命中目标记录。"""
        index = BM25Index()
        index.rebuild(
            [
                MemoryRecord("a", "x", "perception", "塔钥匙交给塞拉斯"),
                MemoryRecord("b", "x", "perception", "The forge is on fire"),
            ]
        )
        chinese = index.search("钥匙")
        english = index.search("forge")
        self.assertEqual([record.id for record in chinese], ["a"])
        self.assertEqual([record.id for record in english], ["b"])

    def test_index_rebuilds_after_store_changes_and_isolates_roles(self):
        """同一 role 新增记录后索引更新，不同 role 不互相召回。"""
        store = MemoryStore()
        store.add(MemoryRecord("x:1", "x", "perception", "磨坊起火"))
        store.add(MemoryRecord("y:1", "y", "perception", "塔钥匙"))
        index = LorebookIndex(store)
        self.assertEqual(
            [record.id for record in index.search("x", "钥匙")], []
        )
        store.add(MemoryRecord("x:2", "x", "perception", "塔钥匙"))
        self.assertEqual(
            [record.id for record in index.search("x", "钥匙")], ["x:2"]
        )
        self.assertEqual(
            [record.id for record in index.search("y", "钥匙")], ["y:1"]
        )


class _FakeToolAPI:
    """捕获工具注册的最小 PluginAPI 替身。"""

    def __init__(self) -> None:
        """初始化空工具表。"""
        self.tools: dict[str, tuple] = {}

    def register_tool(
        self,
        name: str,
        handler,
        *,
        description: str = "",
        schema: dict | None = None,
    ) -> None:
        """记录工具处理器、说明与 schema。"""
        self.tools[name] = (handler, description, schema)


class RecallToolTest(unittest.IsolatedAsyncioTestCase):
    """recall 工具的知识边界、预算、冷却与结果预算。"""

    async def test_recall_filters_secret_and_audience_and_enforces_budget(self):
        """秘密与观众不匹配的记录不返回；每回合调用有上限。"""
        store = MemoryStore()
        store.add(
            MemoryRecord(
                "x:visible", "x", "perception", "塔钥匙在钟楼", importance=4
            )
        )
        store.add(
            MemoryRecord(
                "x:secret", "x", "perception", "暗门钥匙在钟楼", secret=True
            )
        )
        store.add(
            MemoryRecord(
                "x:audience",
                "x",
                "perception",
                "钥匙在别处",
                audience=("npc",),
            )
        )
        tool = RecallTool(
            LorebookIndex(store),
            view_provider=lambda role_id: {
                "present_roles": ["player"],
                "time_index": 0,
            },
            max_results=3,
            max_calls_per_turn=1,
        )
        api = _FakeToolAPI()
        tool.install(api)
        handler = api.tools["recall"][0]
        tool.on_turn_started(TurnStarted("x", "turn-1", "", turn_seq=1))
        result = await handler(
            ToolCall("c1", "recall", {"query": "钥匙"}), "x"
        )
        self.assertTrue(result.ok)
        ids = [item["id"] for item in result.content["results"]]
        self.assertIn("x:visible", ids)
        self.assertNotIn("x:secret", ids)
        self.assertNotIn("x:audience", ids)
        limited = await handler(
            ToolCall("c2", "recall", {"query": "钥匙"}), "x"
        )
        self.assertFalse(limited.ok)
        self.assertEqual(limited.error, "recall_budget")

    async def test_recall_cooldown_counts_completed_turns(self):
        """冷却按已完成的回合推进，冷却结束后恢复调用。"""
        store = MemoryStore()
        store.add(MemoryRecord("x:1", "x", "perception", "塔钥匙"))
        tool = RecallTool(
            LorebookIndex(store),
            view_provider=lambda role_id: {"present_roles": ["player"]},
            max_calls_per_turn=1,
            cooldown_turns=1,
        )
        api = _FakeToolAPI()
        tool.install(api)
        handler = api.tools["recall"][0]
        tool.on_turn_started(TurnStarted("x", "turn-1", "", turn_seq=1))
        first = await handler(ToolCall("c1", "recall", {"query": "钥匙"}), "x")
        self.assertTrue(first.ok)
        tool.on_turn_started(TurnStarted("x", "turn-2", "", turn_seq=2))
        blocked = await handler(
            ToolCall("c2", "recall", {"query": "钥匙"}), "x"
        )
        self.assertFalse(blocked.ok)
        self.assertEqual(blocked.error, "recall_cooldown")
        tool.on_turn_started(TurnStarted("x", "turn-3", "", turn_seq=3))
        third = await handler(ToolCall("c3", "recall", {"query": "钥匙"}), "x")
        self.assertTrue(third.ok)


class WorldInfoTest(unittest.TestCase):
    """World Info 示例：激活、计时、递归与 V2 导入。"""

    def test_order_secondary_logic_and_budget(self):
        """条目按 order 降序、次级键命中并受预算限制。"""
        entries = [
            WorldInfoEntry(
                "low", "x" * 8, keys=("dragon",), order=100
            ),
            WorldInfoEntry(
                "high", "y" * 8, keys=("dragon",), order=200
            ),
            WorldInfoEntry(
                "second",
                "z" * 8,
                keys=("dragon",),
                secondary_keys=("sword",),
                selective=True,
                selective_logic="and_all",
                order=300,
            ),
        ]
        counter = _CharCounter()
        book = WorldInfoBook(entries, token_counter=counter)
        active = book.activate("dragon and sword", ())
        self.assertEqual(
            [entry.id for entry in active], ["second", "high", "low"]
        )
        limited = WorldInfoBook(
            entries, max_tokens=10, token_counter=counter
        )
        self.assertEqual(
            [entry.id for entry in limited.activate("dragon", ())],
            ["high"],
        )

    def test_sticky_cooldown_and_history_delay(self):
        """sticky 到期后进入 cooldown，delay 按历史条数推迟。"""
        entry = WorldInfoEntry(
            "e",
            "lore",
            keys=("dragon",),
            sticky=2,
            cooldown=1,
        )
        delayed = WorldInfoEntry(
            "d", "late lore", keys=("dragon",), delay=2
        )
        book = WorldInfoBook([entry, delayed])
        state = WorldInfoState()
        self.assertEqual(
            [item.id for item in book.activate("dragon", (), state=state)],
            ["e"],
        )
        self.assertEqual(state.sticky["e"], 2)
        self.assertTrue(book.activate("none", (), state=state))
        self.assertTrue(book.activate("none", (), state=state))
        self.assertNotIn("e", state.sticky)
        self.assertEqual(state.cooldown["e"], 1)
        self.assertEqual(book.activate("dragon", (), state=state), [])
        self.assertEqual(
            [
                item.id
                for item in book.activate(
                    "dragon", (), state=state, history_count=2
                )
            ],
            ["d", "e"],
        )

    def test_recursion_activates_follow_up_entry(self):
        """本轮激活内容可触发一轮递归。"""
        entries = [
            WorldInfoEntry(
                "rumor", "a dragon sleeps here", keys=("rumor",), order=200
            ),
            WorldInfoEntry("dragon", "dragon lore", keys=("dragon",)),
        ]
        active = WorldInfoBook(entries, max_recursion=1).activate(
            "you hear a rumor", ()
        )
        self.assertEqual(
            [entry.id for entry in active], ["rumor", "dragon"]
        )

    def test_constant_entry_injects_with_role(self):
        """常量条目直接注入，消息角色来自条目声明。"""
        book = WorldInfoBook(
            [WorldInfoEntry("e", "constant lore", constant=True, role="user")]
        )
        contributor = WorldInfoContributor(book)
        role = _HistoryRole()
        messages = contributor.render(role, {"text": "hello"})
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0].role, "user")
        self.assertEqual(messages[0].content, "constant lore")

    def test_import_character_card_v2(self):
        """V2 信封映射角色卡、开放字段与世界书条目。"""
        payload = {
            "spec": "chara_card_v2",
            "spec_version": "2.0",
            "data": {
                "name": "Old Miller",
                "description": "磨坊主",
                "first_mes": "欢迎",
                "character_book": {
                    "entries": [
                        {
                            "keys": ["mill"],
                            "content": "磨坊在河边",
                            "insertion_order": 50,
                            "position": "before_char",
                            "extensions": {
                                "probability": 80,
                                "role": 1,
                                "depth": 2,
                                "sticky": 1,
                                "selectiveLogic": 3,
                            },
                        }
                    ]
                },
            },
        }
        imported = import_character_card(payload)
        self.assertEqual(imported.card.id, "old-miller")
        self.assertEqual(imported.card.name, "Old Miller")
        self.assertEqual(imported.card.persona, "磨坊主")
        self.assertEqual(
            imported.card.data["tavern"]["first_mes"], "欢迎"
        )
        self.assertEqual(imported.extras["spec"], "chara_card_v2")
        entry = imported.world_info.entries[0]
        self.assertEqual(entry.keys, ("mill",))
        self.assertEqual(entry.order, 50)
        self.assertEqual(entry.position, "before")
        self.assertEqual(entry.role, "user")
        self.assertEqual(entry.depth, 2)
        self.assertEqual(entry.sticky, 1)
        self.assertEqual(entry.selective_logic, "and_all")
        self.assertEqual(entry.probability, 80)


class _HistoryRole:
    """World Info contributor 需要的只读角色替身。"""

    def __init__(self, texts: tuple[str, ...] = ()) -> None:
        """保存角色 id、策略与历史文本。"""
        self.id = "npc"
        self.context_policy = ContextPolicy()
        self._history = tuple(
            HistoryEntry("message", {"text": text})
            for text in texts
        )

    def history_snapshot(self, limit: int | None = None):
        """按 limit 返回独立历史快照。"""
        if limit is None:
            return self._history
        if limit <= 0:
            return ()
        return self._history[-limit:]


class LorebookPluginTest(unittest.IsolatedAsyncioTestCase):
    """Lorebook 外部插件的装配与关闭。"""

    async def test_install_registers_recall_and_close_removes_it(self):
        """插件安装后工具可见，关闭后工具和 contributor 都不再残留。"""
        with tempfile.TemporaryDirectory() as directory:
            harness = await build_scenario(
                save_dir=directory,
                lorebook_plugin=True,
            )
            self.assertIsNotNone(harness.lorebook)
            self.assertTrue(harness.lorebook.installed)
            self.assertIn("recall", harness.pipeline._tools.names())
            self.assertIs(harness.lorebook.store, harness.memory)
            harness.lorebook.close()
            self.assertFalse(harness.lorebook.installed)
            self.assertNotIn("recall", harness.pipeline._tools.names())


class ContextPlanTest(unittest.IsolatedAsyncioTestCase):
    """上下文计划：注入位置、optional 丢弃与逐项 token 统计。"""

    def test_injections_splice_around_and_into_history(self):
        """before/after/in_chat 块按历史位置拼接。"""
        blocks = [
            ContextBlock(
                "static", StabilityTier.STATIC, (Message("system", "sys"),)
            ),
            ContextBlock(
                "before",
                StabilityTier.VOLATILE,
                (Message("system", "before"),),
                position="before_history",
            ),
            ContextBlock(
                "history",
                StabilityTier.APPEND_ONLY,
                (
                    Message("user", "h1"),
                    Message("user", "h2"),
                    Message("user", "h3"),
                ),
            ),
            ContextBlock(
                "note",
                StabilityTier.VOLATILE,
                (Message("system", "note"),),
                position="in_chat",
                depth=1,
            ),
            ContextBlock(
                "after",
                StabilityTier.VOLATILE,
                (Message("system", "after"),),
                position="after_history",
            ),
        ]
        build = AssembledContext(
            blocks, trigger=(Message("user", "now"),)
        )
        self.assertEqual(
            [message.content for message in build.messages],
            ["sys", "before", "h1", "h2", "note", "h3", "after", "now"],
        )

    def test_builder_records_position_mandatory_and_tokens(self):
        """builder 从 contributor 读取注入属性并生成计划项。"""

        class Note(ContextContributor):
            """一个位于历史尾部、可选的来源。"""

            source = "note"
            tier = StabilityTier.VOLATILE
            position = "in_chat"
            depth = 2
            mandatory = False

            def render(self, role, trigger):
                """返回一条固定消息。"""
                return [Message("system", "note")]

        class RolePort:
            """builder 需要的最小角色面。"""

            id = "npc"
            context_policy = ContextPolicy()

            def history_snapshot(self, limit=None):
                """返回空历史。"""
                return ()

            def response_schema(self):
                """返回空 schema。"""
                return {}

        builder = ContextBuilder(token_counter=_CharCounter())
        builder.register(Note())
        build = builder.build(RolePort(), {"text": "hello"})
        self.assertEqual(build.blocks[0].position, "in_chat")
        self.assertEqual(build.blocks[0].depth, 2)
        self.assertFalse(build.blocks[0].mandatory)
        self.assertEqual(build.plan[0].source, "note")
        self.assertFalse(build.plan[0].mandatory)
        self.assertGreater(build.plan[0].tokens, 0)

    async def test_mandatory_overflow_still_fails(self):
        """没有 optional 块可丢时，mandatory 超预算仍然失败。"""
        build = AssembledContext(
            [
                ContextBlock(
                    "static",
                    StabilityTier.STATIC,
                    (Message("system", "x" * 20),),
                ),
                ContextBlock(
                    "history",
                    StabilityTier.APPEND_ONLY,
                    (Message("user", "h"),),
                ),
            ],
            trigger=(Message("user", "now"),),
        )
        with self.assertRaises(ContextCompactionError):
            await ContextBuilder(
                token_counter=_CharCounter()
            ).compact(
                build,
                max_prompt_chars=None,
                max_prompt_tokens=10,
                compact_trigger=1.0,
                options={},
            )

    async def test_optional_source_is_dropped_under_budget(self):
        """预算不足时丢弃 optional 块并在计划中标记。"""
        blocks = [
            ContextBlock(
                "static",
                StabilityTier.STATIC,
                (Message("system", "sysss"),),
            ),
            ContextBlock(
                "optional",
                StabilityTier.VOLATILE,
                (Message("system", "optional"),),
                mandatory=False,
            ),
            ContextBlock(
                "history",
                StabilityTier.APPEND_ONLY,
                (Message("user", "h"),),
            ),
        ]
        build = AssembledContext(
            blocks,
            trigger=(Message("user", "now"),),
            plan=(
                ContextPlanItem("static", StabilityTier.STATIC, tokens=5),
                ContextPlanItem(
                    "optional",
                    StabilityTier.VOLATILE,
                    mandatory=False,
                    tokens=8,
                ),
                ContextPlanItem(
                    "history", StabilityTier.APPEND_ONLY, tokens=1
                ),
            ),
        )
        result = await ContextBuilder(
            token_counter=_CharCounter()
        ).compact(
            build,
            max_prompt_chars=None,
            max_prompt_tokens=10,
            compact_trigger=1.0,
            options={},
        )
        self.assertEqual(
            [block.source for block in result.blocks],
            ["static", "history"],
        )
        dropped = [
            item for item in result.plan if item.source == "optional"
        ]
        self.assertTrue(dropped and dropped[0].dropped)


class ContextCompactionTest(unittest.IsolatedAsyncioTestCase):
    """压缩只处理 APPEND_ONLY 历史，其它层由 builder 固定保护。"""

    async def test_compaction_is_off_by_default(self):
        """未注入策略时即使声明预算也不裁剪。"""
        build = AssembledContext(
            [
                ContextBlock(
                    "history",
                    StabilityTier.APPEND_ONLY,
                    (Message("user", "历史"),),
                )
            ],
            trigger=(Message("user", "当前问题"),),
        )
        result = await ContextBuilder().compact(
            build,
            max_prompt_chars=2,
            options={},
        )
        self.assertIs(result, build)

    def test_heuristic_token_counter(self):
        """中文、英文与 emoji 使用不同权重，空文本为 0。"""
        counter = HeuristicTokenCounter()
        self.assertEqual(counter.estimate(""), 0)
        self.assertGreater(counter.estimate("中文中文"), counter.estimate("abcdef"))
        self.assertGreaterEqual(counter.estimate("🙂"), 2)
        text = "中文" * 100
        truncated = truncate_text_to_tokens(text, 10, counter)
        self.assertTrue(text.startswith(truncated))
        self.assertLessEqual(counter.estimate(truncated), 10)

    async def test_token_budget_truncates_old_rounds_and_keeps_latest(self):
        """token 预算触发时保留最近完整轮，静态层与 trigger 不变。"""

        build = AssembledContext(
            [
                ContextBlock(
                    "instructions",
                    StabilityTier.STATIC,
                    (Message("system", "sys"),),
                ),
                ContextBlock(
                    "history",
                    StabilityTier.APPEND_ONLY,
                    (
                        Message("user", "old-user"),
                        Message("assistant", "old-assistant"),
                        Message("user", "new"),
                        Message("assistant", "ok"),
                    ),
                ),
            ],
            trigger=(Message("user", "now"),),
        )
        result = await ContextBuilder(token_counter=_CharCounter()).compact(
            build,
            max_prompt_chars=None,
            max_prompt_tokens=15,
            compact_trigger=1.0,
            options={},
        )
        history = result.blocks[1].messages
        self.assertEqual(
            [message.content for message in history], ["new", "ok"]
        )
        self.assertEqual(result.blocks[0], build.blocks[0])
        self.assertEqual(result.trigger, build.trigger)

    async def test_token_compactor_summary_and_fallback(self):
        """token 预算下自定义压缩器可产出摘要；超预算输出回退整轮截断。"""

        def build():
            """构造带新旧两轮历史的上下文。"""
            return AssembledContext(
                [
                    ContextBlock(
                        "history",
                        StabilityTier.APPEND_ONLY,
                        (
                            Message("user", "old-user"),
                            Message("assistant", "old-assistant"),
                            Message("user", "new"),
                            Message("assistant", "ok"),
                        ),
                    )
                ],
                trigger=(Message("user", "now"),),
            )

        def summary(request):
            """返回一条短摘要。"""
            self.assertIsNotNone(request.max_tokens)
            return (Message("user", "sum"),)

        result = await ContextBuilder(
            compactor=summary, token_counter=_CharCounter()
        ).compact(
            build(),
            max_prompt_chars=None,
            max_prompt_tokens=12,
            compact_trigger=1.0,
            options={},
        )
        self.assertEqual(
            [message.content for message in result.blocks[0].messages],
            ["sum"],
        )

        def over_budget(request):
            """返回超预算内容，触发回退。"""
            return (Message("user", "x" * 100),)

        result = await ContextBuilder(
            compactor=over_budget, token_counter=_CharCounter()
        ).compact(
            build(),
            max_prompt_chars=None,
            max_prompt_tokens=12,
            compact_trigger=1.0,
            options={},
        )
        self.assertEqual(
            [message.content for message in result.blocks[0].messages],
            ["new", "ok"],
        )

        def failing(request):
            """模拟 provider 网络异常。"""
            raise RuntimeError("summary failed")

        result = await ContextBuilder(
            compactor=failing, token_counter=_CharCounter()
        ).compact(
            build(),
            max_prompt_chars=None,
            max_prompt_tokens=12,
            compact_trigger=1.0,
            options={},
        )
        self.assertEqual(
            [message.content for message in result.blocks[0].messages],
            ["new", "ok"],
        )

    async def test_llm_summary_compactor_keeps_recent_and_updates_cache(self):
        """LLM 摘要保留最新轮，旧前缀命中后只摘要新增轮次。"""

        class _Provider:
            """记录请求并返回递增摘要。"""

            def __init__(self):
                """初始化请求记录。"""
                self.calls = []

            async def complete(self, request):
                """记录请求并返回摘要文本。"""
                self.calls.append(request)
                text = (
                    "old summary"
                    if len(self.calls) == 1
                    else "merged summary"
                )
                return LLMResponse(text=text)

        counter = _CharCounter()
        provider = _Provider()
        compactor = LLMSummaryCompactor(
            provider, model="summary", max_summary_tokens=20
        )
        first_history = (
            Message("user", "old-a"),
            Message("assistant", "old-b"),
            Message("user", "latest"),
            Message("assistant", "ok"),
        )
        first = await compactor(
            CompactionRequest(
                history=first_history,
                max_tokens=1000,
                token_counter=counter,
                options={"keep_recent_ratio": 0.0},
            )
        )
        self.assertEqual(len(provider.calls), 1)
        self.assertIn("<summary>", first[0].content)
        self.assertIn("old summary", first[0].content)
        self.assertEqual(
            [message.content for message in first[-2:]], ["latest", "ok"]
        )

        second_history = (
            Message("user", "old-a"),
            Message("assistant", "old-b"),
            Message("user", "middle"),
            Message("assistant", "middle-ok"),
            Message("user", "latest-2"),
            Message("assistant", "ok-2"),
        )
        second = await compactor(
            CompactionRequest(
                history=second_history,
                max_tokens=1000,
                token_counter=counter,
                options={"keep_recent_ratio": 0.0},
            )
        )
        self.assertEqual(len(provider.calls), 2)
        prompt = provider.calls[1].messages[1].content
        self.assertIn("<previous-summary>", prompt)
        self.assertIn("old summary", prompt)
        self.assertIn("merged summary", second[0].content)
        self.assertEqual(
            [message.content for message in second[-2:]],
            ["latest-2", "ok-2"],
        )

        again = await compactor(
            CompactionRequest(
                history=second_history,
                max_tokens=1000,
                token_counter=counter,
                options={"keep_recent_ratio": 0.0},
            )
        )
        self.assertEqual(len(provider.calls), 2)
        self.assertEqual(again, second)

    async def test_llm_summary_compactor_respects_min_new_messages(self):
        """新增消息不足阈值时不做摘要，回退整轮截断。"""

        class _Provider:
            """记录摘要调用次数。"""

            def __init__(self):
                """初始化调用计数。"""
                self.calls = 0

            async def complete(self, request):
                """返回固定摘要。"""
                self.calls += 1
                return LLMResponse(text="summary")

        history = (
            Message("user", "old-a"),
            Message("assistant", "old-b"),
            Message("user", "latest"),
            Message("assistant", "ok"),
        )
        provider = _Provider()
        compactor = LLMSummaryCompactor(
            provider, max_summary_tokens=20
        )
        skipped = await compactor(
            CompactionRequest(
                history=history,
                max_tokens=1000,
                token_counter=_CharCounter(),
                options={
                    "keep_recent_ratio": 0.0,
                    "summary_min_new_messages": 3,
                },
            )
        )
        self.assertEqual(provider.calls, 0)
        self.assertEqual(
            [message.content for message in skipped],
            ["old-a", "old-b", "latest", "ok"],
        )

        sampled = await compactor(
            CompactionRequest(
                history=history,
                max_tokens=1000,
                token_counter=_CharCounter(),
                options={
                    "keep_recent_ratio": 0.0,
                    "summary_min_new_messages": 2,
                },
            )
        )
        self.assertEqual(provider.calls, 1)
        self.assertIn("<summary>", sampled[0].content)
        self.assertEqual(
            [message.content for message in sampled[-2:]],
            ["latest", "ok"],
        )

    async def test_llm_summary_compactor_falls_back_on_failure(self):
        """摘要 provider 失败时回退整轮截断，不抛出压缩错误。"""

        class _Provider:
            """始终失败的 provider。"""

            def __init__(self):
                """初始化调用计数。"""
                self.calls = 0

            async def complete(self, request):
                """抛出网络错误。"""
                self.calls += 1
                raise RuntimeError("summary failed")

        history = (
            Message("user", "old-" + "x" * 20),
            Message("assistant", "old-" + "y" * 20),
            Message("user", "latest"),
            Message("assistant", "ok"),
        )
        provider = _Provider()
        result = await LLMSummaryCompactor(
            provider, max_summary_tokens=10
        )(
            CompactionRequest(
                history=history,
                max_tokens=20,
                token_counter=_CharCounter(),
                options={"keep_recent_ratio": 0.15},
            )
        )
        self.assertEqual(provider.calls, 1)
        self.assertEqual(
            [message.content for message in result], ["latest", "ok"]
        )

    async def test_compactor_only_sees_history_and_cannot_change_other_layers(self):
        """策略只拿到历史；静态、易变与 trigger 原样保留。"""
        seen = []

        def compact(request):
            """记录请求并替换历史。"""
            seen.append(request)
            return (Message("user", "压缩后"),)

        build = AssembledContext(
            [
                ContextBlock(
                    "instructions",
                    StabilityTier.STATIC,
                    (Message("system", "系统"),),
                ),
                ContextBlock(
                    "history",
                    StabilityTier.APPEND_ONLY,
                    (Message("user", "历史"),),
                ),
                ContextBlock(
                    "state",
                    StabilityTier.VOLATILE,
                    (Message("system", "状态"),),
                ),
            ],
            trigger=(Message("user", "当前"),),
        )
        result = await ContextBuilder(compactor=compact).compact(
            build,
            max_prompt_chars=None,
            options={},
        )
        self.assertEqual(
            [block.source for block in result.blocks],
            ["instructions", "history", "state"],
        )
        self.assertEqual(
            result.blocks[1].messages, (Message("user", "压缩后"),)
        )
        self.assertEqual(result.trigger, build.trigger)
        self.assertEqual(seen[0].history, (Message("user", "历史"),))

    def test_compaction_adapts_and_validates_history(self):
        """列表输出被适配为元组，非法元素和超预算输出被拒绝。"""
        request = CompactionRequest(
            history=(Message("user", "历史"),),
            max_chars=10,
            options={},
        )
        self.assertEqual(
            validate_compaction_result(request, [Message("user", "新")]),
            (Message("user", "新"),),
        )
        with self.assertRaises(ContextCompactionError):
            validate_compaction_result(request, ("bad",))
        with self.assertRaises(ContextCompactionError):
            validate_compaction_result(request, "bad")

        over_budget = CompactionRequest(
            history=(Message("user", "历史"),),
            max_chars=1,
            options={},
        )
        with self.assertRaises(ContextCompactionError):
            validate_compaction_result(
                over_budget, (Message("user", "历史"),)
            )

    def test_character_strategy_drops_oldest_rounds(self):
        """字符策略只从最旧轮次开始移除历史。"""
        history = (
            Message("user", "第一轮第一轮"),
            Message("assistant", "回答回答"),
            Message("user", "第二轮"),
            Message("assistant", "回答"),
        )
        request = CompactionRequest(history=history, max_chars=6)
        result = compact_characters(request)
        self.assertEqual(
            [message.content for message in result],
            ["第二轮", "回答"],
        )

    def test_character_strategy_keeps_latest_round_under_tiny_budget(self):
        """预算小于最新轮时仍保底最新轮，与 token 路径语义一致。"""
        history = (
            Message("user", "第一轮很长很长"),
            Message("assistant", "旧回答"),
            Message("user", "最新问题"),
            Message("assistant", "最新回答"),
        )
        request = CompactionRequest(history=history, max_chars=2)
        result = compact_characters(request)
        self.assertEqual(
            [message.content for message in result],
            ["最新问题", "最新回答"],
        )

    def test_character_strategy_keeps_leading_context_with_first_round(self):
        """首个 user 之前的历史属于第一轮，不单独成轮被裁掉。"""
        history = (
            Message("system", "场景背景"),
            Message("user", "最新问题"),
            Message("assistant", "最新回答"),
        )
        request = CompactionRequest(history=history, max_chars=1)
        result = compact_characters(request)
        self.assertEqual(
            [message.content for message in result],
            ["场景背景", "最新问题", "最新回答"],
        )

    async def test_char_path_falls_back_when_compactor_fails(self):
        """字符路径压缩器失败时回退整轮截断，不硬中止回合。"""
        def broken(request):
            """模拟摘要器在字符预算下抛错。"""
            raise ContextCompactionError("摘要器不可用")

        build = AssembledContext(
            [
                ContextBlock(
                    "history",
                    StabilityTier.APPEND_ONLY,
                    (
                        Message("user", "旧问题"),
                        Message("assistant", "旧回答"),
                        Message("user", "新问题"),
                        Message("assistant", "新回答"),
                    ),
                ),
            ]
        )
        result = await ContextBuilder(compactor=broken).compact(
            build,
            max_prompt_chars=8,
            options={},
        )
        history = result.blocks[0].messages
        self.assertEqual(
            [message.content for message in history],
            ["新问题", "新回答"],
        )

    async def test_summary_cache_reuses_overlap_after_window_slide(self):
        """历史窗口滑动后按内容重叠复用旧摘要，只增量摘要新增消息。"""
        class _Provider:
            """记录摘要请求。"""

            def __init__(self):
                """初始化调用记录。"""
                self.calls = []

            async def complete(self, request):
                """记录请求并返回摘要。"""
                self.calls.append(request)
                return LLMResponse(
                    text="old summary" if len(self.calls) == 1 else "merged"
                )

        provider = _Provider()
        compactor = LLMSummaryCompactor(
            provider, model="summary", max_summary_tokens=20
        )
        counter = _CharCounter()
        first = (
            Message("user", "old-a"),
            Message("assistant", "old-b"),
            Message("user", "middle"),
            Message("assistant", "middle-ok"),
            Message("user", "latest"),
            Message("assistant", "ok"),
        )
        await compactor(
            CompactionRequest(
                history=first,
                max_tokens=1000,
                token_counter=counter,
                options={"keep_recent_ratio": 0.0},
            )
        )
        # 窗口前移一轮：old-a/old-b 滑出，latest-2 轮进入。
        second = (
            Message("user", "middle"),
            Message("assistant", "middle-ok"),
            Message("user", "latest"),
            Message("assistant", "ok"),
            Message("user", "latest-2"),
            Message("assistant", "ok-2"),
        )
        result = await compactor(
            CompactionRequest(
                history=second,
                max_tokens=1000,
                token_counter=counter,
                options={"keep_recent_ratio": 0.0},
            )
        )
        self.assertEqual(len(provider.calls), 2)
        prompt = provider.calls[1].messages[1].content
        self.assertIn("<previous-summary>", prompt)
        self.assertIn("old summary", prompt)
        self.assertNotIn("old-a", prompt)
        self.assertIn("user: latest", prompt)
        self.assertIn("merged", result[0].content)
        self.assertEqual(
            [message.content for message in result[-2:]],
            ["latest-2", "ok-2"],
        )

    async def test_non_history_over_budget_is_rejected_with_or_without_history(
        self,
    ):
        """非历史层超预算时直接失败；有历史时也不把其它层交给压缩策略。"""
        for has_history in (True, False):
            with self.subTest(has_history=has_history):
                called = []

                def compact(request):
                    """记录不应发生的调用。"""
                    called.append(request)
                    return request.history

                blocks = [
                    ContextBlock(
                        "instructions",
                        StabilityTier.STATIC,
                        (Message("system", "系统"),),
                    )
                ]
                if has_history:
                    blocks.append(
                        ContextBlock(
                            "history",
                            StabilityTier.APPEND_ONLY,
                            (Message("user", "历史"),),
                        )
                    )
                build = AssembledContext(
                    blocks, trigger=(Message("user", "当前"),)
                )
                with self.assertRaises(ContextCompactionError):
                    await ContextBuilder(
                        compactor=compact if has_history else compact_characters
                    ).compact(
                        build,
                        max_prompt_chars=2,
                        options={},
                    )
                if has_history:
                    self.assertEqual(called, [])

    async def test_multiple_history_blocks_are_rejected(self):
        """上下文中只能有一个 APPEND_ONLY 历史块。"""
        build = AssembledContext(
            [
                ContextBlock(
                    "history_a",
                    StabilityTier.APPEND_ONLY,
                    (Message("user", "甲"),),
                ),
                ContextBlock(
                    "history_b",
                    StabilityTier.APPEND_ONLY,
                    (Message("user", "乙"),),
                ),
            ]
        )
        with self.assertRaises(ContextCompactionError):
            await ContextBuilder(compactor=compact_characters).compact(
                build,
                max_prompt_chars=None,
                options={},
            )

    def test_turn_strategy_keeps_complete_rounds(self):
        """按轮裁剪不会拆开 assistant 工具调用与 tool 结果。"""
        history = (
            Message("user", "第一轮"),
            Message("assistant", "调用", tool_calls=()),
            Message("tool", "结果", tool_call_id="call:1"),
            Message("user", "第二轮"),
            Message("assistant", "回答"),
        )
        request = CompactionRequest(
            history=history,
            options={"max_turns": 1},
        )
        result = compact_turns(request)
        self.assertEqual(
            [message.content for message in result],
            ["第二轮", "回答"],
        )



class JsonRecordStoreTest(unittest.TestCase):
    """JSONL 记录流的形状、连续序号与原子写入边界。"""


    def test_corrupt_json_records_are_rejected(self):
        """损坏 JSON、非法记录形状与不连续序号都不能进入记录流。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "records.jsonl"
            store = JsonRecordStore(path)
            corrupt = (
                '{"seq":1,"kind":"x","data":{"value":NaN}}\n',
                "null\n",
                "{not-json}\n",
                json.dumps({"history": []}) + "\n",
                json.dumps({"kind": "observation", "data": {}}) + "\n",
                json.dumps({"seq": True, "kind": "x", "data": {}}) + "\n",
                json.dumps({"seq": "1", "kind": "x", "data": {}}) + "\n",
                json.dumps({"seq": 1, "kind": "x", "data": {}, "extra": 1}) + "\n",
                (
                    json.dumps({"seq": 1, "kind": "x", "data": {}}) + "\n"
                    + json.dumps({"seq": 1, "kind": "x", "data": {}}) + "\n"
                ),
            )
            for text in corrupt:
                with self.subTest(text=text):
                    path.write_text(text, encoding="utf-8")
                    Path(str(path) + ".commit").write_text(
                        json.dumps({"bytes": len(text.encode("utf-8"))}) + "\n",
                        encoding="utf-8",
                    )
                    with self.assertRaises(ValueError):
                        store.read()

    def test_torn_tail_line_is_truncated_and_append_continues(self):
        """崩溃留下的无换行尾行被截断，后续追加保持序号连续。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "records.jsonl"
            store = JsonRecordStore(path)
            store.append("x", {})
            with path.open("ab") as handle:
                handle.write(b'{"seq":2,"kind":')
            records = JsonRecordStore(path).read()
            self.assertEqual([record.seq for record in records], [1])
            appended = JsonRecordStore(path).append("y", {})
            self.assertEqual(appended.seq, 2)
            self.assertEqual(
                [record.kind for record in store.read()], ["x", "y"]
            )

    def test_failed_append_preserves_previous_snapshot(self):
        """追加失败时旧记录流仍可完整读取。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "records.jsonl"
            store = JsonRecordStore(path)
            store.append("msg_append", {"entry": {"payload": {"text": "旧"}}})
            with patch.object(
                JsonRecordStore,
                "_append_lines",
                side_effect=OSError("disk full"),
            ):
                with self.assertRaises(OSError):
                    store.append("msg_append", {"entry": {"payload": {"text": "新"}}})
            self.assertEqual(
                store.read()[0].data["entry"]["payload"]["text"],
                "旧",
            )

    def test_invalid_append_preserves_previous_snapshot(self):
        """非法批次在写盘前被拒绝，旧记录流不变。"""
        with tempfile.TemporaryDirectory() as directory:
            store = JsonRecordStore(Path(directory) / "records.jsonl")
            store.append("msg_append", {"entry": {"payload": {"text": "旧"}}})
            for items in (
                [("msg_append", {"entry": {"payload": {"text": "新"}}}), ("", {})],
                [("msg_append", {"value": float("inf")})],
                [("kind", object())],
            ):
                with self.subTest(items=items):
                    with self.assertRaises(ValueError):
                        store.append_many(items)
                    self.assertEqual(
                        store.read()[0].data["entry"]["payload"]["text"],
                        "旧",
                    )

    def test_index_failure_does_not_hide_durable_record(self):
        """索引追加失败时记录仍成功，下一次读取重建索引后序号连续。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "records.jsonl"
            store = JsonRecordStore(path)
            original = store._append_index
            calls = {"n": 0}

            def fail_once(offsets, final_size):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise OSError("index disk full")
                return original(offsets, final_size)

            with patch.object(store, "_append_index", side_effect=fail_once):
                first = store.append("a", {"value": 1})
                self.assertEqual(first.seq, 1)
            self.assertEqual(
                [record.data["value"] for record in store.read()], [1]
            )
            second = store.append("b", {"value": 2})
            self.assertEqual(second.seq, 2)
            self.assertEqual(
                [record.seq for record in store.read()], [1, 2]
            )

    def test_tail_read_refresh_keeps_full_read_current(self):
        """尾部读取刷新签名后，全量与按 kind 读取不能返回过期缓存。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "records.jsonl"
            first = JsonRecordStore(path)
            first.append("x", {"value": 1})
            second = JsonRecordStore(path)
            second.append("x", {"value": 2})
            self.assertEqual(
                [record.seq for record in first.read(after_seq=1)], [2]
            )
            self.assertEqual(
                [record.data["value"] for record in first.read()], [1, 2]
            )
            self.assertEqual(
                [record.data["value"] for record in first.read(kind="x")],
                [1, 2],
            )

    def test_read_filters_limit_and_clear(self):
        """读取支持种类过滤、序号水位、限额与显式清空。"""
        with tempfile.TemporaryDirectory() as directory:
            store = JsonRecordStore(Path(directory) / "records.jsonl")
            store.append_many([
                ("msg_append", {"value": 1}),
                ("rolecard_update", {"value": 2}),
                ("msg_append", {"value": 3}),
            ])
            self.assertEqual(
                [record.data["value"] for record in store.read(kind="msg_append")],
                [1, 3],
            )
            self.assertEqual(
                [record.data["value"] for record in store.read(after_seq=1, limit=1)],
                [2],
            )
            store.clear()
            self.assertEqual(store.read(), [])

    def test_tail_read_skips_corrupt_older_records(self):
        """after_seq 读取从索引偏移开始，不解析更早的损坏区域。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "records.jsonl"
            store = JsonRecordStore(path)
            store.append_many(
                [("a", {"v": 1}), ("b", {"v": 2}), ("c", {"v": 3})]
            )
            self.assertTrue(Path(str(path) + ".idx").exists())
            raw = path.read_bytes()
            first_end = raw.index(b"\n") + 1
            corrupt = b"x" * (first_end - 1) + b"\n"
            path.write_bytes(corrupt + raw[first_end:])
            tail = JsonRecordStore(path).read(after_seq=1)
            self.assertEqual(
                [(record.seq, record.kind) for record in tail],
                [(2, "b"), (3, "c")],
            )
            with self.assertRaises(ValueError):
                JsonRecordStore(path).read()

    def test_inconsistent_index_offsets_trigger_rebuild(self):
        """中间条目偏移不连续时索引整体失效，回退到记录流重扫。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "records.jsonl"
            store = JsonRecordStore(path)
            store.append_many(
                [("a", {"v": 1}), ("b", {"v": 2}), ("c", {"v": 3})]
            )
            index_path = Path(str(path) + ".idx")
            lines = index_path.read_text(encoding="utf-8").splitlines()
            second = json.loads(lines[1])
            second["offset"] = 0
            lines[1] = json.dumps(second)
            index_path.write_text(
                "\n".join(lines) + "\n", encoding="utf-8"
            )
            reopened = JsonRecordStore(path)
            self.assertEqual(
                [(record.seq, record.kind) for record in reopened.read(after_seq=1)],
                [(2, "b"), (3, "c")],
            )
            self.assertEqual(len(reopened.read()), 3)

    def test_kind_read_skips_unrelated_lines(self):
        """按种类读取只解析命中行；无关行的损坏不影响结果。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "records.jsonl"
            store = JsonRecordStore(path)
            store.append_many(
                [("keep", {"v": 1}), ("skip", {"v": 2}), ("keep", {"v": 3})]
            )
            lines = path.read_bytes().splitlines(keepends=True)
            broken = b"x" * (len(lines[1]) - 1) + b"\n"
            path.write_bytes(lines[0] + broken + lines[2])
            self.assertEqual(
                [
                    record.data["v"]
                    for record in JsonRecordStore(path).read(kind="keep")
                ],
                [1, 3],
            )

    def test_roundtrip_keeps_record_shape(self):
        """JSONL 往返保留记录种类、开放数据与连续序号。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "records.jsonl"
            store = JsonRecordStore(path)
            store.append_many([
                ("msg_append", {"entry": {"kind": "observation", "payload": {"text": "问", "distance": 12}, "source_id": "y", "meta": {"zone": "square"}}}),
                ("msg_append", {"entry": {"kind": "speech", "payload": {"text": "答"}}}),
            ])
            records = JsonRecordStore(path).read()
            self.assertEqual(
                [(record.kind, record.data["entry"]["kind"]) for record in records],
                [("msg_append", "observation"), ("msg_append", "speech")],
            )
            self.assertEqual(records[0].data["entry"]["payload"], {"text": "问", "distance": 12})
            self.assertEqual(records[0].data["entry"]["source_id"], "y")
            self.assertEqual(records[0].data["entry"]["meta"], {"zone": "square"})
            self.assertEqual([record.seq for record in records], [1, 2])

    def test_uncommitted_tail_is_rolled_back_to_marker(self):
        """崩溃时已写入但未更新提交标记的尾部批次在重开时被回卷。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "records.jsonl"
            store = JsonRecordStore(path)
            store.append_many([("a", {"v": 1}), ("b", {"v": 2})])
            committed_size = path.stat().st_size
            with path.open("ab") as handle:
                handle.write(
                    json.dumps(
                        {"seq": 3, "kind": "x", "data": {"v": 3}}
                    ).encode("utf-8")
                    + b"\n"
                )
                handle.flush()
            self.assertGreater(path.stat().st_size, committed_size)
            reopened = JsonRecordStore(path)
            self.assertEqual(
                [record.seq for record in reopened.read()], [1, 2]
            )
            self.assertEqual(path.stat().st_size, committed_size)
            appended = reopened.append("c", {"v": 4})
            self.assertEqual(appended.seq, 3)
            self.assertEqual(
                [record.data["v"] for record in reopened.read()], [1, 2, 4]
            )


class SqliteRecordStoreTest(unittest.TestCase):
    """SQLite 后端的批次事务、WAL 设置与读取语义。"""

    def test_roundtrip_filters_reopen_and_clear(self):
        """追加、过滤、限额、重开与清空保持连续序号。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "records.sqlite3"
            store = SqliteRecordStore(path)
            store.append_many(
                [("a", {"v": 1}), ("b", {"v": 2}), ("a", {"v": 3})]
            )
            self.assertEqual(
                [record.data["v"] for record in store.read(kind="a")],
                [1, 3],
            )
            self.assertEqual(
                [record.seq for record in store.read(after_seq=1, limit=1)],
                [2],
            )
            store.close()
            reopened = SqliteRecordStore(path)
            self.assertEqual(
                [record.data["v"] for record in reopened.read()], [1, 2, 3]
            )
            self.assertEqual(reopened.latest_seq, 3)
            reopened.clear()
            self.assertEqual(reopened.read(), [])
            self.assertEqual(reopened.append("x", {"v": 4}).seq, 1)
            reopened.close()

    def test_failed_batch_rolls_back_without_gap(self):
        """批次中途失败时整批回滚，后续序号不跳号。"""
        with tempfile.TemporaryDirectory() as directory:
            store = SqliteRecordStore(Path(directory) / "records.sqlite3")
            store.append("ok", {"v": 1})
            connection = store._connection
            self.assertIsNotNone(connection)
            connection.execute(
                "CREATE TRIGGER reject_boom BEFORE INSERT ON records "
                "WHEN NEW.kind = 'boom' BEGIN "
                "SELECT RAISE(ABORT, 'boom'); END"
            )
            with self.assertRaises(sqlite3.IntegrityError):
                store.append_many(
                    [("ok", {"v": 2}), ("boom", {"v": 3}), ("ok", {"v": 4})]
                )
            self.assertEqual(
                [record.data["v"] for record in store.read()], [1]
            )
            self.assertEqual(store.append("ok", {"v": 5}).seq, 2)
            store.close()

    def test_wal_mode_and_close_are_explicit(self):
        """数据库使用 WAL，关闭后拒绝继续读写且重复关闭幂等。"""
        with tempfile.TemporaryDirectory() as directory:
            store = SqliteRecordStore(Path(directory) / "records.sqlite3")
            connection = store._connection
            self.assertIsNotNone(connection)
            mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(mode, "wal")
            store.close()
            store.close()
            with self.assertRaises(RuntimeError):
                store.append("x", {"v": 1})
