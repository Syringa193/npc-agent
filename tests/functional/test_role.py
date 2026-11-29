"""Role 域测试：视图、历史、原子写回、上下文、记忆与存档。"""


from pathlib import Path
from unittest.mock import Mock, patch
import json
import tempfile
import unittest
from collections.abc import Sequence

from conversation.actions import default_action_registry
from conversation.role import (
    RoleCard,
    RoleManager,
    RolePatch,
    RoleUpdateRegistry,
    RoleView,
)
from conversation.role.role import Role
from conversation.role.services import RoleServices
from conversation.role.context.builder import ContextBuilder
from conversation.role.context.compaction import (
    CompactionReport,
    CompactionRequest,
    CompactionResult,
    ContextCompactionError,
    compact_characters,
    compact_turns,
    validate_compaction_result,
)
from conversation.role.context.sources import DialogueHistory
from conversation.role.context.state import RoleStateContributor
from conversation.role.hooks import RoleHooks
from conversation.role.hooks.hook_bus import HookBus
from conversation.role.store.memory import (
    MemoryContributor,
    MemoryRecord,
    MemoryService,
    MemoryStore,
)
from conversation.role.store.memory.retrieval import summarize_records
from conversation.role.store.memory.sync import history_record, sync_store
from conversation.role.provider.mock import MockProvider
from conversation.role.store.record_store import (
    JsonRecordStore,
    MemoryRecordStore,
)
from conversation.turn_events import HistoryCommitted, TurnAborted, TurnCompleted
from conversation.role.types import (
    ContextBlock,
    ContextBuild,
    ContextPolicy,
    HistoryEntry,
    LLMRequest,
    LLMResponse,
    GameView,
    Message,
    Record,
    RecordStore,
    RoleHookContext,
    RolePatch,
    RoleUpdate,
    StabilityTier,
    default_role_update_registry,
    ToolCall,
    ToolCallContext,
    TurnPhase,
    TurnToken,
)
from conversation.effects import default_effect_registry
from conversation.event_stream import EventStream
from outbound.output_port import ActionResult
from pipeline import Pipeline


def _role_services(records: RecordStore | None = None, **overrides) -> RoleServices:
    """创建最小角色服务，默认使用内存记录流。"""
    options = {
        "context": ContextBuilder(),
        "provider": MockProvider(),
        "records": records if records is not None else MemoryRecordStore(),
        "hooks": RoleHooks(),
        "events": EventStream(),
        "game_view_provider": lambda role_id: None,
        "effects": default_effect_registry(),
        "actions": default_action_registry(),
    }
    options.update(overrides)
    return RoleServices(**options)


def _attached_role(card: RoleCard, **overrides) -> Role:
    """创建已装配记录服务的角色。"""
    role = Role(card)
    role.attach_services(_role_services(**overrides))
    return role


class RoleViewContractTest(unittest.TestCase):
    """角色跨层只读合同。"""

    def setUp(self) -> None:
        """准备一个带配置与秘密的角色。"""
        card = RoleCard(
            "x",
            "测试",
            "设定",
            goals=["旧目标"],
            secrets=["秘密"],
            fallback_lines=["……"],
            plugin_config={"mode": "old", "nested": {"value": 0}},
        )
        self.role = _attached_role(card)

    def test_public_reads_are_independent_snapshots(self):
        """角色、状态与历史快照都不暴露活角色的可变数据。"""
        view = self.role.view()
        view.card.plugin_config["mode"] = "mutated-in-view"
        view.card.plugin_config["nested"]["value"] = 2
        card = self.role.card
        card.plugin_config["mode"] = "mutated-in-card"
        self.role.replace_state({"nested": {"value": 1}})
        state = self.role.state
        state["nested"]["value"] = 3
        self.assertEqual(self.role.card.plugin_config["mode"], "old")
        self.assertEqual(self.role.card.plugin_config["nested"]["value"], 0)
        self.assertEqual(self.role.state, {"nested": {"value": 1}})

        self.role.apply(
            RolePatch(
                history=(
                    HistoryEntry("dialogue", {"text": "回答"}, source_id="x"),
                )
            )
        )
        self.role.update_card({"goals": ["新目标"]})
        self.assertEqual(self.role.turn_count, 1)
        self.assertEqual(view.card.goals, ("旧目标",))

    def test_role_card_copies_nested_input_data(self):
        """角色卡不与调用方传入的嵌套配置共享可变对象。"""
        nested = {"value": 1}
        card = RoleCard("x", data={"nested": nested})
        nested["value"] = 2
        self.assertEqual(card.data["nested"]["value"], 1)

    def test_game_view_validates_identity_and_data(self):
        """GameView 只接受非空身份、版本与字典数据。"""
        with self.assertRaises(ValueError):
            GameView("", "1", {})
        with self.assertRaises(ValueError):
            GameView("x", "", {})
        with self.assertRaises(TypeError):
            GameView("x", "1", [])
        data = {"nested": {"value": 1}}
        view = GameView("x", "1", data)
        data["nested"]["value"] = 2
        self.assertEqual(view.data["nested"]["value"], 1)

    def test_update_card_updates_data_and_derived_policies(self):
        """卡补丁合并开放数据并刷新派生策略，未知顶层字段仍忽略。"""
        applied = self.role.update_card(
            {
                "data": {"custom": {"value": 2}, "new_field": True},
                "context_config": {"history_window": 3},
                "tool_config": {"allowed": ["look"], "max_calls_per_round": 2},
                "unknown": "ignored",
            }
        )
        self.assertEqual(
            applied, ("context_config", "data", "tool_config")
        )
        self.assertEqual(self.role.card.data["custom"], {"value": 2})
        self.assertTrue(self.role.card.data["new_field"])
        self.assertNotIn("unknown", self.role.card.data)
        self.assertEqual(self.role.context_policy.options["history_window"], 3)
        self.assertTrue(self.role.tool_policy.allows("look"))
        self.assertEqual(self.role.tool_policy.max_calls_per_round, 2)

    def test_update_card_rejects_invalid_config_without_replacing_card(self):
        """配置形状非法时不替换角色卡。"""
        before = self.role.card
        with self.assertRaises(ValueError):
            self.role.update_card({"context_config": "bad"})
        self.assertEqual(self.role.card, before)
        with self.assertRaises(ValueError):
            self.role.update_card({"tool_config": {"max_rounds": "bad"}})
        self.assertEqual(self.role.card, before)


class RoleUpdateRegistryTest(unittest.TestCase):
    """角色更新注册表的同步约束。"""

    def test_reentrant_apply_is_rejected(self):
        """更新 handler 不能借活 Role 重入提交入口破坏原子性。"""
        registry = RoleUpdateRegistry()

        def reenter(target, update):
            """尝试在提交临界区内再次应用补丁。"""
            target.apply(RolePatch(history=(HistoryEntry("observation", {"text": "x"}),)))

        registry.register("reenter", reenter)
        role = _attached_role(RoleCard("x"), role_updates=registry)
        with self.assertRaises(RuntimeError):
            role.apply(RolePatch(updates=(RoleUpdate("reenter", {}),)))
        self.assertEqual(role.history_snapshot(), ())

    def test_async_updates_are_rejected_and_coroutines_closed(self):
        """异步或隐藏协程更新都不能绕过同步原子提交。"""
        role = Role(RoleCard("x"))
        registry = RoleUpdateRegistry()
        created = []

        async def update(target, patch):
            """不应被等待的协程更新。"""
            return None

        def async_handler(target, patch):
            """直接返回协程。"""
            return update(target, patch)

        def hidden_async(target, patch):
            """记录隐藏协程，供测试确认已关闭。"""
            coroutine = update(target, patch)
            created.append(coroutine)
            return coroutine

        registry.register("async", async_handler)
        registry.register("hidden_async", hidden_async)
        for kind in ("async", "hidden_async"):
            with self.subTest(kind=kind):
                with self.assertRaises(TypeError):
                    registry.apply_all(role, (RoleUpdate(kind, {}),))
        self.assertIsNone(created[0].cr_frame)


class RoleManagerContractTest(unittest.TestCase):
    """角色域门面只暴露快照与命令，不返回活 Role。"""

    def test_manager_owns_role_access_and_writes(self):
        """打开、读取、观察、卡更新与提交都经管理器完成。"""
        backing = MemoryRecordStore()
        store = Mock(spec=RecordStore)
        store.read.side_effect = backing.read
        store.append_many.side_effect = backing.append_many
        roles = RoleManager(
            store,
            services_factory=lambda role_id: _role_services(store),
        )

        view = roles.open(RoleCard("x", "测试", "设定"))
        self.assertIsInstance(view, RoleView)
        self.assertFalse(hasattr(roles, "get"))
        self.assertFalse(hasattr(roles, "store"))
        self.assertTrue(roles.has("x"))
        self.assertEqual(roles.ids(), ("x",))

        self.assertEqual(roles.records("archived"), [])
        store.read.assert_called_with()

        roles.record_observation(
            "x", HistoryEntry("observation", {"text": "看见"})
        )
        self.assertEqual(roles.last_seq("x"), 1)
        self.assertEqual(roles.history("x")[0].payload["text"], "看见")
        entry = roles.history("x")[0]
        record = next(r for r in roles.records("x") if r.kind == "msg_append")
        self.assertEqual(entry.recorded_at, record.data["entry"]["recorded_at"])
        self.assertEqual(entry.record_id, str(record.seq))
        self.assertEqual(roles.update_card("x", {"persona": "新设定"}), ("persona",))
        self.assertEqual(roles.view("x").card.persona, "新设定")

        patch = roles.apply(
            "x", RolePatch(history=(HistoryEntry("dialogue", {"text": "回答"}),))
        )
        self.assertEqual(patch.history[0].seq, 2)
        self.assertEqual(store.append_many.call_count, 3)
        self.assertEqual(
            [record.kind for record in roles.records("x")],
            ["msg_append", "rolecard_update", "role_snapshot", "msg_append"],
        )
        self.assertIsNone(roles.update_card("missing", {"persona": "无"}))

        self.assertTrue(roles.close("x"))
        reopened = roles.open(RoleCard("x", "测试", "设定"))
        self.assertEqual(reopened.card.persona, "新设定")
        self.assertEqual(
            [entry.payload for entry in roles.history("x")],
            [{"text": "看见"}, {"text": "回答"}],
        )

    def test_replay_uses_snapshots_without_rerunning_update_handlers(self):
        """自定义更新在打开时只恢复快照，不重复执行 handler。"""
        backing = MemoryRecordStore()
        registry = default_role_update_registry()
        calls = []

        def mood(target, update):
            """记录 handler 调用并写入角色状态。"""
            calls.append(update.data)
            target.replace_state({"mood": update.data["mood"]})

        registry.register("mood", mood)
        roles = RoleManager(
            backing,
            services_factory=lambda role_id: _role_services(
                backing, role_updates=registry
            ),
        )
        roles.open(RoleCard("x"))
        roles.apply(
            "x",
            RolePatch(updates=(RoleUpdate("mood", {"mood": "calm"}),)),
        )
        self.assertEqual(calls, [{"mood": "calm"}])
        roles.close("x")
        reopened = roles.open(RoleCard("x"))
        self.assertEqual(calls, [{"mood": "calm"}])
        self.assertEqual(reopened.state, {"mood": "calm"})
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
            await hooks.after_context_build(context, ContextBuild([]))

        hooks.on_before_tool_call(lambda context, call: "yes")
        allowed = await hooks.before_tool_call(
            context, ToolCallContext("npc", ToolCall("1", "look", {}))
        )
        self.assertFalse(allowed)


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
        return LLMResponse(text='{"version": 1, "say": "done", "actions": []}')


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

        messages = DialogueHistory().render(RoleViewStub(), {}, None)
        self.assertEqual([message.role for message in messages], ["system", "user"])
        self.assertEqual(
            [message.content for message in messages],
            ["系统事实", "玩家说话"],
        )


class RoleHistoryTest(unittest.IsolatedAsyncioTestCase):
    """历史条目类型与持久化。"""

    def _role(self) -> Role:
        """构造一个最小角色。"""
        return _attached_role(RoleCard("x", "测试", "设定"))

    def test_observation_then_commit(self):
        """观察保存开放载荷；提交只追加台词；回合数只数发言。"""
        role = self._role()
        role.record_observation(
            HistoryEntry(
                "observation",
                {"text": "你好", "salience": 0.9, "custom": {"x": 1}},
                source_id="player",
            )
        )
        role.apply(
            RolePatch(
                history=(
                    HistoryEntry(
                        "dialogue", {"text": "回答"}, source_id=role.id
                    ),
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

    def test_apply_assigns_fresh_seq_ignoring_caller_value(self):
        """历史序号由 Role 分配，调用方传入的 seq 不生效。"""
        role = self._role()
        patch = role.apply(
            RolePatch(
                history=(HistoryEntry("observation", {"text": "x"}, seq=99),)
            )
        )
        self.assertEqual(patch.history[0].seq, 1)
        self.assertEqual(role.last_seq, 1)
        self.assertEqual(role.history_snapshot()[0].seq, 1)

    def test_apply_rolls_back_card_mutation(self):
        """自定义更新修改活卡后失败，也会恢复到提交前。"""
        role = self._role()

        class _Services:
            """模拟改卡后抛错的更新处理器。"""

            def apply_updates(self, target, updates):
                """通过角色域写方法修改活卡后失败。"""
                target.update_card({"data": {"hacked": True}})
                raise RuntimeError("boom")

            def append_records(self, items):
                """不持久化。"""
                return []

        role.attach_services(_Services())
        with self.assertRaises(RuntimeError):
            role.apply(RolePatch(updates=(RoleUpdate("custom", {}),)))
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

    def test_snapshot_is_immutable_copy(self):
        """history_snapshot 不暴露可变容器。"""
        role = self._role()
        role.apply(
            RolePatch(
                history=(
                    HistoryEntry(
                        "observation", {"text": "一", "nested": {"value": 1}}
                    ),
                )
            )
        )
        snapshot = role.history_snapshot()
        role.apply(
            RolePatch(history=(HistoryEntry("observation", {"text": "二"}),))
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
                    _FakeRole("x", []), {"text": "磨坊怎么了？"}, None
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
            {"version": 1, "records": {"x": [record]}},
            {"version": 1, "records": {}, "history_seen": {"x": "5"}},
            {"version": 1, "records": {}, "events_seen": {"x": "event"}},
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
            {},
            GameView(
                "x",
                "test",
                {
                    "time": "夜晚",
                    "location": "磨坊",
                    "relationships": {
                        "zeta": {"trust": 0.2},
                        "player": {"trust": 0.8},
                    },
                    "mood": {"emotion": "紧张"},
                },
            ),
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
    """builder 只调用显式策略并校验结果。"""

    async def test_compaction_is_off_by_default(self):
        """未注入策略时即使声明预算也不裁剪。"""
        trigger = (Message("user", "当前问题"),)
        build = ContextBuild(
            [ContextBlock("instructions", StabilityTier.STATIC, (Message("system", "系统" * 20),))],
            trigger=trigger,
        )
        result = await ContextBuilder().compact(
            build,
            role_id="npc",
            turn_id="t",
            history_count=0,
            max_prompt_chars=5,
            options={},
        )
        self.assertIs(result, build)

    async def test_compactor_cannot_retain_mutable_result_aliases(self):
        """策略保留结果引用时，不能在返回后改写已校验上下文。"""
        retained = []

        def compact(request):
            """保存策略结果引用，返回带工具参数的上下文。"""
            call = ToolCall("1", "look", {"target": "original"})
            build = ContextBuild(
                [ContextBlock(
                    "history",
                    StabilityTier.APPEND_ONLY,
                    (Message("assistant", "调用", tool_calls=(call,)),),
                )],
                data={"nested": {"value": 1}},
            )
            total = sum(len(message.content) for message in build.messages)
            before = sum(len(message.content) for message in request.build.messages)
            result = CompactionResult(
                build, CompactionReport(True, "retain", before, total)
            )
            retained.append(result)
            return result

        result = await ContextBuilder(compactor=compact).compact(
            ContextBuild([], data={"nested": {"value": 1}}),
            role_id="npc",
            turn_id="t",
            history_count=0,
            max_prompt_chars=None,
            options={},
        )
        retained[0].build.blocks[0].messages[0].tool_calls[0].arguments["target"] = "changed"
        retained[0].build.data["nested"]["value"] = 2
        self.assertEqual(
            result.blocks[0].messages[0].tool_calls[0].arguments["target"],
            "original",
        )
        self.assertEqual(result.data["nested"]["value"], 1)

    def test_compaction_rejects_changed_data_and_inconsistent_report(self):
        """开放数据不能借压缩改写，未触发报告也不能伪装修改。"""
        build = ContextBuild([], data={"value": 1})
        request = CompactionRequest("npc", "t", build, 0, None, {})
        invalid = [
            CompactionResult(
                ContextBuild([], data={"value": 2}),
                CompactionReport(True, "test", 0, 0),
            ),
            CompactionResult(
                build,
                CompactionReport(False, "test", 99, 0),
            ),
            CompactionResult(
                ContextBuild([ContextBlock(
                    "history", StabilityTier.APPEND_ONLY, (Message("user", "新"),)
                )], data={"value": 1}),
                CompactionReport(False, "test", 0, 1),
            ),
        ]
        for result in invalid:
            with self.subTest(result=result):
                with self.assertRaises(ContextCompactionError):
                    validate_compaction_result(request, result)


    def test_character_strategy_drops_whole_blocks_and_keeps_trigger(self):
        """字符策略从尾部整块移除并保留当前 trigger。"""
        trigger = (Message("user", "现在"),)
        blocks = [
            ContextBlock("instructions", StabilityTier.STATIC, (Message("system", "系统"),)),
            ContextBlock("history", StabilityTier.APPEND_ONLY, (Message("user", "历史"),)),
            ContextBlock("game_view", StabilityTier.VOLATILE, (Message("system", "状态"),)),
        ]
        request = CompactionRequest(
            role_id="npc",
            turn_id="t",
            build=ContextBuild(blocks, trigger=trigger),
            history_count=1,
            max_prompt_chars=4,
            options={},
        )
        result = compact_characters(request)
        self.assertEqual([block.source for block in result.build.blocks], ["instructions"])
        self.assertEqual(result.build.messages[-1], trigger[0])
        self.assertTrue(result.report.applied)
        self.assertEqual(result.report.dropped_blocks, 2)

    async def test_trigger_over_budget_is_rejected(self):
        """不可移除的 trigger 自身超限时明确失败。"""
        trigger = (Message("user", "超过预算"),)
        build = ContextBuild([], trigger=trigger)
        with self.assertRaises(ContextCompactionError):
            await ContextBuilder(compactor=compact_characters).compact(
                build,
                role_id="npc",
                turn_id="t",
                history_count=0,
                max_prompt_chars=2,
                options={},
            )

    def test_turn_strategy_keeps_complete_rounds(self):
        """按轮裁剪不会拆开 assistant 工具调用与 tool 结果。"""
        trigger = (Message("user", "当前"),)
        history = (
            Message("user", "第一轮"),
            Message("assistant", "调用", tool_calls=()),
            Message("tool", "结果", tool_call_id="call:1"),
            Message("user", "第二轮"),
            Message("assistant", "回答"),
        )
        block = ContextBlock("history", StabilityTier.APPEND_ONLY, history)
        request = CompactionRequest(
            role_id="npc",
            turn_id="t",
            build=ContextBuild([block], trigger=trigger),
            history_count=5,
            max_prompt_chars=None,
            options={"max_turns": 1},
        )
        result = compact_turns(request)
        self.assertEqual(
            [message.content for message in result.build.blocks[0].messages],
            ["第二轮", "回答"],
        )
        self.assertEqual(result.report.dropped_messages, 3)

    def test_compaction_rejects_invalid_shape_budget_and_trigger_order(self):
        """结果形状、预算报告与 trigger 位置都违反压缩合同时统一拒绝。"""
        trigger = (Message("user", "当前"),)
        request = CompactionRequest(
            role_id="npc",
            turn_id="t",
            build=ContextBuild([], trigger=trigger),
            history_count=0,
            max_prompt_chars=None,
            options={},
        )

        class MovedBuild(ContextBuild):
            """把 trigger 移到消息开头的恶意结果。"""

            @property
            def messages(self):
                """返回 trigger 在前的消息序列。"""
                return list(self.trigger) + [
                    message for block in self.blocks for message in block.messages
                ]

        moved = CompactionResult(
            MovedBuild(
                [
                    ContextBlock(
                        "history",
                        StabilityTier.APPEND_ONLY,
                        (Message("system", "后续"),),
                    )
                ],
                trigger=trigger,
            ),
            CompactionReport(True, "test", 4, 4),
        )
        invalid = (
            (object(), None),
            (
                CompactionResult(
                    ContextBuild([], trigger=trigger),
                    CompactionReport(True, "test", 2, 99),
                ),
                None,
            ),
            (moved, None),
        )
        for result, budget in invalid:
            with self.subTest(result=result):
                with self.assertRaises(ContextCompactionError):
                    validate_compaction_result(
                        request, result, max_prompt_chars=budget
                    )

        over_budget = CompactionResult(
            ContextBuild([], trigger=trigger),
            CompactionReport(True, "test", 2, 2),
        )
        with self.assertRaises(ContextCompactionError):
            validate_compaction_result(
                request, over_budget, max_prompt_chars=1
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
                json.dumps({"version": 7, "history": []}) + "\n",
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
