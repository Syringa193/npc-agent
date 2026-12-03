"""Role 域测试：视图、历史、原子写回、上下文与测试记忆示例。"""


import json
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
    compact_characters,
    compact_turns,
    validate_compaction_result,
)
from conversation.role.context.sources import DialogueHistory, RoleStateContributor
from conversation.role.hooks import RoleHookAPI, RoleHooks
from conversation.role.hooks.hook_bus import HookBus
from conversation.role.protocols import StoreProtocol
from conversation.role.role import Role
from conversation.role.store.record_store import JsonRecordStore, MemoryRecordStore
from conversation.role.store.role_store import RoleStore
from conversation.role.types import (
    AssembledContext,
    ContextBlock,
    ContextPolicy,
    HistoryEntry,
    LLMRequest,
    LLMRequestOptions,
    LLMResponse,
    Message,
    ModelResponse,
    Record,
    RoleHookContext,
    RolePatch,
    RoleUpdate,
    StabilityTier,
    ToolCall,
    ToolCallContext,
    ToolExchange,
    ToolLoopState,
    ToolResult,
    TurnPhase,
    TurnToken,
)
from conversation.turn_events import HistoryCommitted, TurnAborted, TurnCompleted
from conversation.types import EventStream, GameView
from outbound.output_port import ActionResult
from pipeline import Pipeline
from tests.support.memory import (
    MemoryContributor,
    MemoryRecord,
    MemoryService,
    MemoryStore,
)
from tests.support.memory.retrieval import summarize_records
from tests.support.memory.sync import history_record, sync_store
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
                HistoryEntry("dialogue", {"text": "回答"}, source_id="x")
            )
        )
        _apply(self.role,
            RoleUpdate("card", {"goals": ["新目标"]})
        )
        self.assertEqual(self.role.turn_count, 1)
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
                        HistoryEntry("dialogue", {"text": "回答"})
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
        response = ModelResponse(say="ok")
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


class _RoleToolProvider:
    """先请求工具，再返回最终台词的 provider。"""

    def __init__(self, tool_name: str = "ping") -> None:
        """保存两次模型请求与首轮工具名。"""
        self.requests: list[LLMRequest] = []
        self.tool_name = tool_name

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """第一轮返回原生工具调用，第二轮返回台词。"""
        self.requests.append(request)
        if len(self.requests) == 1:
            return LLMResponse(
                text="",
                tool_calls=[ToolCall("call:1", self.tool_name, {})],
            )
        return LLMResponse(text='{"say": "done", "actions": []}')


class _RoleTurnHost:
    """RoleAgent 需要的最小回合宿主。"""

    def __init__(self, token: TurnToken) -> None:
        """保存当前令牌与相位。"""
        self.current_token = token
        self.phase = TurnPhase.IDLE

    def advance_phase(self, phase: TurnPhase) -> None:
        """更新观测相位。"""
        self.phase = phase

    def raise_if_aborted(self) -> None:
        """测试宿主不中止。"""
        return None

    def raise_if_token_invalid(self, token: TurnToken) -> None:
        """测试宿主不淘汰令牌。"""
        return None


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

    def test_message_roles_and_unknown_kinds(self):
        """observation 遵循 message_role，未知 kind 不进入默认上下文。"""
        class RoleViewStub:
            """提供历史与上下文策略的测试角色。"""

            id = "x"
            context_policy = ContextPolicy()

            def history_snapshot(self, limit=None):
                """返回固定历史投影。"""
                return (
                    HistoryEntry(
                        "observation",
                        {"text": "系统事实"},
                        message_role="system",
                    ),
                    HistoryEntry(
                        "observation",
                        {"text": "玩家说话"},
                        message_role="user",
                    ),
                    HistoryEntry("custom", {"text": "插件私有"}),
                )

        messages = DialogueHistory().render(RoleViewStub(), {})
        self.assertEqual([message.role for message in messages], ["system", "user"])
        self.assertEqual(
            [message.content for message in messages],
            ["系统事实", "玩家说话"],
        )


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
            [message.content for block in build.blocks for message in block.messages],
            ["一", "二"],
        )
        self.assertEqual(build.trigger, (Message("user", "三"),))


class RoleHistoryTest(unittest.IsolatedAsyncioTestCase):
    """历史条目类型与持久化。"""

    def _role(self) -> Role:
        """构造一个最小角色。"""
        return _make_role(RoleCard("x", "测试", "设定"))

    def test_observation_then_commit(self):
        """观察保存开放载荷；提交只追加台词；回合数只数发言。"""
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
                    "dialogue", {"text": "回答"}, source_id=role.id
                )
            )
        )
        history = role.history_snapshot()
        self.assertEqual(
            [entry.kind for entry in history],
            ["observation", "dialogue"],
        )
        self.assertEqual(history[0].source_id, "player")
        self.assertEqual(history[0].payload["custom"], {"x": 1})
        self.assertEqual(history[1].payload, {"text": "回答"})
        self.assertEqual(role.turn_count, 1)
        self.assertEqual(
            [entry.payload["text"] for entry in role.history_snapshot(1)],
            ["回答"],
        )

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
        pipeline.events.on_event(HistoryCommitted, lambda event: events.append("committed"))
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
            HistoryEntry("dialogue", {"text": "你好"}, source_id="player"),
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

    async def test_non_history_over_budget_is_rejected_before_compaction(self):
        """非历史上下文超预算时直接失败，不把其它层交给压缩策略。"""
        called = []

        def compact(request):
            """记录不应发生的调用。"""
            called.append(request)
            return request.history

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
            ],
            trigger=(Message("user", "当前"),),
        )
        with self.assertRaises(ContextCompactionError):
            await ContextBuilder(compactor=compact).compact(
                build,
                max_prompt_chars=2,
                options={},
            )
        self.assertEqual(called, [])

    async def test_no_history_still_checks_non_history_budget(self):
        """没有可压缩历史时，非历史层超预算也直接失败。"""
        build = AssembledContext(
            [
                ContextBlock(
                    "instructions",
                    StabilityTier.STATIC,
                    (Message("system", "系统"),),
                )
            ],
            trigger=(Message("user", "当前"),),
        )
        with self.assertRaises(ContextCompactionError):
            await ContextBuilder(compactor=compact_characters).compact(
                build,
                max_prompt_chars=2,
                options={},
            )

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
                    with self.assertRaises(ValueError):
                        store.read()

    def test_failed_replace_preserves_previous_snapshot(self):
        """原子替换失败时旧记录流仍可完整读取。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "records.jsonl"
            store = JsonRecordStore(path)
            store.append("msg_append", {"entry": {"payload": {"text": "旧"}}})
            with patch(
                "conversation.role.store.record_store.os.replace",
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

    def test_roundtrip_keeps_record_shape(self):
        """JSONL 往返保留记录种类、开放数据与连续序号。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "records.jsonl"
            store = JsonRecordStore(path)
            store.append_many([
                ("msg_append", {"entry": {"kind": "observation", "payload": {"text": "问", "distance": 12}, "source_id": "y", "meta": {"zone": "square"}}}),
                ("msg_append", {"entry": {"kind": "dialogue", "payload": {"text": "答"}}}),
            ])
            records = JsonRecordStore(path).read()
            self.assertEqual(
                [(record.kind, record.data["entry"]["kind"]) for record in records],
                [("msg_append", "observation"), ("msg_append", "dialogue")],
            )
            self.assertEqual(records[0].data["entry"]["payload"], {"text": "问", "distance": 12})
            self.assertEqual(records[0].data["entry"]["source_id"], "y")
            self.assertEqual(records[0].data["entry"]["meta"], {"zone": "square"})
            self.assertEqual([record.seq for record in records], [1, 2])
