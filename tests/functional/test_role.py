"""Role 域测试：视图、历史、原子写回、上下文、记忆与存档。"""


from pathlib import Path
from unittest.mock import Mock, patch
import json
import tempfile
import unittest
from collections.abc import Sequence

from conversation.actions import default_action_registry
from conversation.tool_registry import ToolRegistry
from conversation.role import (
    Role,
    RoleCard,
    RoleManager,
    RolePatch,
    RoleServices,
    RoleUpdateRegistry,
    RoleView,
)
from conversation.role.agent.response_parse import DefaultResponseParse
from conversation.role.agent.result_router import DefaultResultRouter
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
from conversation.role.context.state import RoleStateContributor
from conversation.role.hooks import RoleHookAPI, RoleHooks
from conversation.role.store.memory import (
    MemoryContributor,
    MemoryRecord,
    MemoryService,
    MemoryStore,
    install as install_memory,
)
from conversation.role.store.memory.retrieval import query_text, summarize_records
from conversation.role.store.memory.sync import history_record, sync_store
from conversation.role.provider.mock import MockProvider
from conversation.role.store import StoreKeyError, atomic_write_json
from conversation.role.store.json_store import JsonRoleStore
from conversation.turn_events import HistoryCommitted, TurnAborted, TurnCompleted
from conversation.role.types import (
    ContextBlock,
    ContextBuild,
    HistoryEntry,
    LLMRequest,
    LLMResponse,
    Message,
    ModelResponse,
    RoleHookContext,
    RoleRecord,
    RoleUpdate,
    StabilityTier,
    ToolCall,
    ToolCallContext,
    TurnPhase,
    TurnToken,
)
from conversation.effects import default_effect_registry
from conversation.event_stream import EventStream
from conversation.types import Activation
from outbound.output_port import ActionResult
from pipeline import Pipeline
from tests.support.assets import load_role_cards
from tests.support.harness import build as build_scenario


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
        self.role = Role(card)

    def test_role_surface_is_state_and_invariants(self):
        """Role 只暴露状态与写入不变量，不暴露策略实现或可变历史。"""
        for name in (
            "effects",
            "action_registry",
            "commit_turn",
            "append_entry",
            "save",
            "services",
            "history",
        ):
            self.assertFalse(hasattr(self.role, name), name)

    def test_view_is_an_independent_snapshot(self):
        """视图是深拷贝快照，修改它不影响活角色。"""
        view = self.role.view()
        self.assertIsNot(view.card, self.role.card)
        self.assertEqual(view.card.goals, ("旧目标",))
        self.assertFalse(hasattr(view, "goals"))
        self.assertFalse(hasattr(view, "start_mode"))
        self.assertFalse(hasattr(view, "last_active_at"))

        view.card.plugin_config["mode"] = "mutated-in-view"
        view.card.plugin_config["nested"]["value"] = 2
        self.assertEqual(self.role.card.plugin_config["mode"], "old")
        self.assertEqual(self.role.card.plugin_config["nested"]["value"], 0)

        self.role.apply(
            RolePatch(
                history=(
                    HistoryEntry("dialogue", {"say": "回答"}, source_id="x"),
                )
            )
        )
        self.role.update_card({"goals": ["新目标"]})

        self.assertEqual(self.role.turn_count, 1)
        self.assertEqual(view.card.goals, ("旧目标",))

    def test_open_card_data_can_be_updated(self):
        """角色卡的开放 data 可合并更新，未知顶层字段仍忽略。"""
        self.role.update_card(
            {
                "data": {"custom": {"value": 2}, "new_field": True},
                "unknown": "ignored",
            }
        )
        self.assertEqual(self.role.card.data["custom"], {"value": 2})
        self.assertTrue(self.role.card.data["new_field"])
        self.assertNotIn("unknown", self.role.card.data)

    def test_role_card_copies_nested_input_data(self):
        """角色卡不与调用方传入的嵌套配置共享可变对象。"""
        nested = {"value": 1}
        card = RoleCard("x", data={"nested": nested})
        nested["value"] = 2
        self.assertEqual(card.data["nested"]["value"], 1)

    def test_role_card_loader_preserves_explicit_data(self):
        """内容加载器合并显式 data 与未知顶层字段，不重复包裹 data。"""
        with tempfile.TemporaryDirectory() as directory:
            roles = Path(directory) / "roles"
            roles.mkdir()
            (roles / "x.json").write_text(
                json.dumps(
                    {
                        "id": "x",
                        "name": "测试",
                        "persona": "设定",
                        "data": {"explicit": 1, "shared": "explicit"},
                        "custom": 2,
                        "shared": "top",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            card = load_role_cards(Path(directory))[0]
        self.assertEqual(
            card.data,
            {"explicit": 1, "custom": 2, "shared": "explicit"},
        )

    def test_history_snapshot_is_a_tuple(self):
        """历史快照是不可变 tuple，并支持 limit。"""
        self.role.apply(
            RolePatch(history=(HistoryEntry("observation", {"text": "问"}),))
        )
        self.role.apply(
            RolePatch(
                history=(
                    HistoryEntry("dialogue", {"say": "答"}, source_id="x"),
                )
            )
        )
        snapshot = self.role.history_snapshot()
        self.assertIsInstance(snapshot, tuple)
        self.assertEqual(
            [entry.payload.get("text") or entry.payload.get("say") for entry in snapshot],
            ["问", "答"],
        )
        self.assertEqual(len(self.role.history_snapshot(1)), 1)

    def test_update_card_refreshes_derived_policies(self):
        """卡补丁只应用已知字段，派生策略读取最新配置。"""
        applied = self.role.update_card(
            {
                "context_config": {"history_window": 3},
                "tool_config": {"allowed": ["look"], "batch_size": 2},
                "unknown": "ignored",
            }
        )
        self.assertEqual(applied, ("context_config", "tool_config"))
        self.assertEqual(self.role.context_policy.options["history_window"], 3)
        self.assertTrue(self.role.tool_policy.allows("look"))
        self.assertEqual(self.role.tool_policy.options["batch_size"], 2)
        self.assertEqual(self.role.card.context_config["history_window"], 3)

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

    def test_async_handler_is_rejected(self):
        """异步 handler 不被调用，提交直接失败。"""
        role = Role(RoleCard("x"))
        registry = RoleUpdateRegistry()

        async def handler(target, update):
            """不应被执行的异步更新。"""
            return None

        registry.register("async", handler)
        with self.assertRaises(TypeError):
            registry.apply_all(role, (RoleUpdate("async", {}),))

    def test_sync_handler_returning_coroutine_is_closed(self):
        """同步 handler 暗中返回协程时也必须拒绝并关闭，避免后台副作用。"""
        role = Role(RoleCard("x"))
        registry = RoleUpdateRegistry()
        created = []

        async def update(target, patch):
            """不应被等待的协程更新。"""
            return None

        def handler(target, patch):
            """返回未等待协程，模拟隐藏异步更新。"""
            coroutine = update(target, patch)
            created.append(coroutine)
            return coroutine

        registry.register("hidden_async", handler)
        with self.assertRaises(TypeError):
            registry.apply_all(role, (RoleUpdate("hidden_async", {}),))
        self.assertIsNone(created[0].cr_frame)


class RoleManagerContractTest(unittest.TestCase):
    """角色域门面只暴露快照与命令，不返回活 Role。"""

    def test_manager_accepts_custom_hooks_factory(self):
        """角色钩子栈可通过工厂独立替换。"""
        class CustomHooks(RoleHooks):
            """测试用钩子实现。"""

        manager = RoleManager(
            Mock(),
            hooks_factory=lambda parent: CustomHooks(parent),
        )
        self.assertIsInstance(manager.global_hooks, CustomHooks)
        self.assertIsInstance(manager.new_hooks(), CustomHooks)

    def test_manager_owns_role_access_and_writes(self):
        """打开、读取、观察、卡更新与提交都经管理器完成。"""
        store = Mock()
        store.load.return_value = RoleRecord()
        roles = RoleManager(
            store,
            services_factory=lambda role_id: RoleServices(
                context=ContextBuilder(),
                provider=MockProvider(),
                store=store,
                hooks=RoleHooks(),
                events=EventStream(),
                game_view_provider=lambda role_id: None,
                effects=default_effect_registry(),
                actions=default_action_registry(),
            ),
        )

        view = roles.open(RoleCard("x", "测试", "设定"))
        self.assertIsInstance(view, RoleView)
        self.assertFalse(hasattr(roles, "get"))
        self.assertFalse(hasattr(roles, "store"))
        self.assertTrue(roles.has("x"))
        self.assertEqual(roles.ids(), ("x",))

        saved = RoleRecord(history=[HistoryEntry("observation", {"text": "旧存档"})])
        store.load.return_value = saved
        self.assertIs(roles.load_saved_role("archived"), saved)
        store.load.assert_called_with("archived")

        roles.record_observation(
            "x", HistoryEntry("observation", {"text": "看见"})
        )
        self.assertEqual(roles.last_seq("x"), 1)
        self.assertEqual(roles.history("x")[0].payload["text"], "看见")
        self.assertEqual(roles.update_card("x", {"persona": "新设定"}), ("persona",))
        self.assertEqual(roles.view("x").card.persona, "新设定")

        patch = roles.apply(
            "x", RolePatch(history=(HistoryEntry("dialogue", {"say": "回答"}),))
        )
        self.assertEqual(patch.history[0].seq, 2)
        self.assertEqual(store.save.call_count, 2)
        self.assertIsNone(roles.update_card("missing", {"persona": "无"}))


class RoleHooksOverrideTest(unittest.IsolatedAsyncioTestCase):
    """角色钩子覆盖栈与回调返回值约束。"""

    async def test_out_of_order_unsubscribe_does_not_restore_removed_override(self):
        """先退 A 再退 B 时不会恢复已退出的 A。"""
        hooks = RoleHooks()
        default_parser = DefaultResponseParse()
        default_router = DefaultResultRouter()
        first_parser = DefaultResponseParse()
        second_parser = DefaultResponseParse()
        first_router = DefaultResultRouter()
        second_router = DefaultResultRouter()

        remove_first_parser = hooks.register_response_parse(first_parser)
        remove_second_parser = hooks.register_response_parse(second_parser)
        remove_first_router = hooks.register_result_router(first_router)
        remove_second_router = hooks.register_result_router(second_router)

        remove_first_parser()
        remove_first_router()
        remove_second_parser()
        remove_second_router()

        self.assertIs(hooks.response_parse(default_parser), default_parser)
        self.assertIs(hooks.result_router(default_router), default_router)

    async def test_invalid_transform_and_gate_results_are_rejected(self):
        """错误 transform 类型抛出，错误 gate 类型按否决处理。"""
        hooks = RoleHooks()
        context = RoleHookContext(TurnToken("npc:1", "npc", 1, 0), "reply")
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
    """观察保存成功，但回合提交保存失败。"""

    def __init__(self) -> None:
        """初始化保存次数与最近一次磁盘历史。"""
        self.save_calls = 0
        self.saved_history: list[HistoryEntry] = []

    def load(self, role_id: str) -> RoleRecord:
        """返回空角色记录。"""
        return RoleRecord()

    def save(self, role_id: str, history: Sequence[HistoryEntry]) -> None:
        """第二次保存模拟磁盘失败。"""
        self.save_calls += 1
        if self.save_calls == 2:
            raise OSError("disk full")
        self.saved_history = list(history)

    def delete(self, role_id: str) -> bool:
        """报告没有可删除记录。"""
        return False

    def list_ids(self) -> tuple[str, ...]:
        """返回空存档列表。"""
        return ()


class _RecordingOutput:
    """记录已经交给游戏的动作。"""

    def __init__(self) -> None:
        """初始化动作列表。"""
        self.actions: list[object] = []

    async def execute(self, role_id: str, action: object) -> ActionResult:
        """记录动作并报告执行成功。"""
        self.actions.append(action)
        return ActionResult(True)


class RoleHistoryTest(unittest.IsolatedAsyncioTestCase):
    """历史条目类型与持久化。"""

    def _role(self) -> Role:
        """构造一个最小角色。"""
        return Role(RoleCard("x", "测试", "设定"))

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
                        "dialogue", {"say": "回答"}, source_id=role.id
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
        self.assertEqual(history[1].payload, {"say": "回答"})
        self.assertEqual(role.turn_count, 1)

    async def test_runtime_preserves_payload_without_text_or_kind(self):
        """没有 text/kind 的任意 key-value 信号也能原样进入历史。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(save_dir=directory)
            payload = {
                "gesture": "wave",
                "amplitude": 0.7,
                "custom": {"visible_to": ["blacksmith"]},
            }
            result = await h.pipeline.perceive_role(
                "blacksmith",
                payload,
                source_id="player",
                activation=Activation.NEVER,
            )
            self.assertIsNone(result)
            entry = h.pipeline.get_role_history("blacksmith")[0]
            self.assertEqual(entry.payload, payload)
            self.assertEqual(entry.kind, "observation")

    def test_empty_patch_adds_nothing(self):
        """空补丁不写历史，回合数不涨。"""
        role = self._role()
        role.apply(RolePatch())
        self.assertEqual(role.history_snapshot(), ())
        self.assertEqual(role.turn_count, 0)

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

    def test_apply_copies_input_payload_into_history(self):
        """提交后修改调用方原载荷不影响角色历史。"""
        role = self._role()
        payload = {"text": "x", "nested": {"value": 1}}
        role.apply(RolePatch(history=(HistoryEntry("observation", payload),)))
        payload["nested"]["value"] = 2
        self.assertEqual(
            role.history_snapshot()[0].payload["nested"]["value"], 1
        )

    def test_apply_rolls_back_in_place_card_mutation(self):
        """自定义更新原地改卡后失败，也会恢复到提交前。"""
        role = self._role()

        class _Services:
            """模拟原地改卡后抛错的更新处理器。"""

            def apply_updates(self, target, updates):
                """直接修改活卡后失败。"""
                target.card.data["hacked"] = True
                raise RuntimeError("boom")

            def save_history(self, role_id, history):
                """不持久化。"""

        role.attach_services(_Services())
        with self.assertRaises(RuntimeError):
            role.apply(RolePatch(updates=(RoleUpdate("custom", {}),)))
        self.assertNotIn("hacked", role.card.data)
        self.assertEqual(role.history_snapshot(), ())

    async def test_rejected_observation_is_persisted(self):
        """gate 拒绝的观察仍立即写入角色存档。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(
                save_dir=directory,
                activation_overrides={
                    "blacksmith": {"threshold": 0.9, "cooldown_seconds": 0}
                },
            )
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "低声细语", "salience": 0.1},
                source_id="world",
            )
            self.assertIsNone(result)
            saved = h.pipeline.get_saved_role("blacksmith")
            self.assertEqual(
                [(entry.kind, entry.payload) for entry in saved.history],
                [("observation", {"text": "低声细语", "salience": 0.1})],
            )

    def test_store_roundtrip_preserves_payload_and_source(self):
        """存档往返保留观察类型、开放载荷与来源。"""
        role = self._role()
        role.record_observation(
            HistoryEntry(
                "observation",
                {"kind": "heard_speech", "text": "远处有人喊", "distance": 12},
                source_id="y",
                meta={"zone": "square"},
            )
        )
        role.apply(
            RolePatch(
                history=(
                    HistoryEntry(
                        "dialogue", {"say": "听见了"}, source_id=role.id
                    ),
                )
            )
        )
        with tempfile.TemporaryDirectory() as directory:
            store = JsonRoleStore(Path(directory))
            store.save("x", list(role.history_snapshot()))
            loaded = store.load("x")
        self.assertEqual(
            [entry.kind for entry in loaded.history],
            ["observation", "dialogue"],
        )
        self.assertEqual(loaded.history[0].payload["distance"], 12)
        self.assertEqual(loaded.history[0].source_id, "y")
        self.assertEqual(loaded.history[0].meta, {"zone": "square"})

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
            "x", {"text": "听你说"}, source_id="player", intent="reply"
        )

        self.assertIsNone(result)
        self.assertEqual(events, ["aborted"])
        self.assertEqual(aborted[0].reason, "commit_failed")
        self.assertEqual(output.actions, [])
        self.assertEqual(len(pipeline.get_role_history("x")), 1)
        self.assertEqual(len(store.saved_history), 1)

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


class MemoryStrategyInstallTest(unittest.TestCase):
    """记忆能力通过可替换策略安装，而不是绑定具体实现。"""

    def test_custom_strategy_is_used_for_contributor(self):
        """自定义 MemoryStrategy 的 contributor 被安装且返回原策略。"""
        class _Strategy:
            """记录 contributor 调用次数的自定义策略。"""

            def __init__(self) -> None:
                """初始化调用计数。"""
                self.calls = 0

            def contributor(self):
                """返回一个默认状态来源作为占位。"""
                self.calls += 1
                return RoleStateContributor()

        api = RoleHookAPI(RoleHooks(), builder=ContextBuilder())
        strategy = _Strategy()
        try:
            self.assertIs(install_memory(api, strategy=strategy), strategy)
            self.assertEqual(strategy.calls, 1)
        finally:
            api.close()


class MemorySyncTest(unittest.TestCase):
    """历史条目 -> 记忆记录。"""

    def test_observation_becomes_perception(self):
        """观察条目记为 perception，来源取自 meta。"""
        record = history_record(
            "x",
            0,
            HistoryEntry(
                "observation",
                {"text": "磨坊起火"},
                source_id="world",
            ),
            {},
        )
        self.assertEqual(record.kind, "perception")
        self.assertIn("磨坊起火", record.text)

    def test_dialogue_entry(self):
        """对话条目记为 dialogue，玩家/角色区分。"""
        record = history_record(
            "x",
            1,
            HistoryEntry("dialogue", {"text": "你好"}, source_id="player"),
            {},
        )
        self.assertEqual(record.kind, "dialogue")
        self.assertIn("玩家", record.text)


class MemoryContributionTest(unittest.TestCase):
    """检索注入与状态渲染。"""

    def test_contributor_renders_retrieved_memory(self):
        """有非秘密记忆时渲染 [你记得]。"""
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
        contributor = MemoryContributor(store)
        role = _FakeRole("x", [])
        messages = contributor.render(role, "reply", {"text": "磨坊怎么了？"}, {})
        text = "\n".join(m.content for m in messages)
        self.assertIn("[你记得]", text)
        self.assertIn("磨坊起火", text)

    def test_service_binds_contributor_to_authoritative_store(self):
        """记忆中心创建的来源与摘要共享同一权威存储。"""
        store = MemoryStore()
        store.add(MemoryRecord("x:1", "x", "perception", "磨坊起火", importance=5))
        service = MemoryService(store)
        contributor = service.contributor()
        messages = contributor.render(_FakeRole("x", []), "reply", {"text": "磨坊"}, {})
        self.assertIn("磨坊起火", "\n".join(message.content for message in messages))
        self.assertIs(service.store, store)

    def test_store_returns_independent_records(self):
        """记忆查询返回深拷贝，修改结果不污染存储。"""
        store = MemoryStore()
        store.add(MemoryRecord("x:1", "x", "perception", "原记录"))
        records = store.for_role("x")
        records[0].text = "已修改"
        self.assertEqual(store.for_role("x")[0].text, "原记录")

    def test_store_copies_added_record(self):
        """添加记录后调用者修改原对象不会污染权威记忆。"""
        store = MemoryStore()
        record = MemoryRecord("x:1", "x", "perception", "原记录")
        store.add(record)
        record.text = "已修改"
        self.assertEqual(store.for_role("x")[0].text, "原记录")

    def test_memory_store_rejects_legacy_version(self):
        """记忆存档只接受当前版本。"""
        with self.assertRaises(ValueError):
            MemoryStore.from_dict({"version": 0, "records": {}})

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

    def test_service_store_is_read_only(self):
        """记忆中心不允许重新绑定权威存储。"""
        service = MemoryService()
        with self.assertRaises(AttributeError):
            service.store = MemoryStore()

    def test_role_state_relationships_are_sorted(self):
        """关系输出按目标稳定排序，不受字典插入顺序影响。"""
        contributor = RoleStateContributor()
        messages = contributor.render(
            _FakeRole("x", []),
            "reply",
            {},
            {
                "_memory": {
                    "relationships": {
                        "zeta": {"trust": 0.2},
                        "alpha": {"trust": 0.8},
                    }
                }
            },
        )
        text = "\n".join(message.content for message in messages)
        self.assertLess(text.index("对alpha"), text.index("对zeta"))

    def test_role_state_contributor_renders_relationships(self):
        """角色状态 contributor 渲染场景与关系。"""
        contributor = RoleStateContributor()
        role = _FakeRole("x", [])
        messages = contributor.render(
            role,
            "reply",
            {},
            {
                "_memory": {
                    "time": "夜晚",
                    "location": "磨坊",
                    "relationships": {"player": {"trust": 0.8}},
                    "mood": {"emotion": "紧张"},
                }
            },
        )
        text = "\n".join(m.content for m in messages)
        self.assertIn("地点：磨坊", text)
        self.assertIn("对player", text)

    def test_summarize_creates_pinned_record(self):
        """摘要器生成 pinned summary。"""
        store = MemoryStore()
        for index in range(3):
            store.add(
                MemoryRecord(
                    id=f"x:{index}",
                    role_id="x",
                    kind="perception",
                    text=f"事件{index}",
                    importance=5,
                )
            )
        summary = summarize_records(store, "x", summary_id="s1")
        self.assertIsNotNone(summary)
        self.assertTrue(summary.pinned)
        self.assertIn("事件0", summary.text)

    def test_summary_preserves_audience_and_returns_copy(self):
        """摘要保留来源受众并返回独立对象。"""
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
        self.assertEqual(summary.audience, ("npc", "player"))
        summary.text = "已修改"
        stored = store.for_role("x")[-1]
        self.assertEqual(stored.text, "私密事件")

    def test_summary_with_disjoint_audiences_is_not_created(self):
        """来源没有共同受众时不生成可能泄漏的摘要。"""
        store = MemoryStore()
        store.add(
            MemoryRecord(
                "x:1", "x", "perception", "甲", importance=5, audience=("a",)
            )
        )
        store.add(
            MemoryRecord(
                "x:2", "x", "perception", "乙", importance=5, audience=("b",)
            )
        )
        self.assertIsNone(summarize_records(store, "x", summary_id="s1"))

    def test_query_text_passthrough(self):
        """检索查询直接使用触发文本。"""
        self.assertEqual(query_text("磨坊怎么了"), "磨坊怎么了")


class ContextCompactionTest(unittest.IsolatedAsyncioTestCase):
    """builder 只调用显式策略并校验结果。"""

    def test_context_build_messages_are_derived(self):
        """messages 由 blocks 顺序与 trigger 派生，不再是独立字段。"""
        trigger = (Message("user", "问"),)
        block = ContextBlock(
            "history",
            StabilityTier.APPEND_ONLY,
            (Message("assistant", "答"),),
        )
        build = ContextBuild([block], trigger=trigger)
        self.assertEqual([message.content for message in build.messages], ["答", "问"])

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

    async def test_compaction_deep_copies_open_data(self):
        """压缩重建不共享 ContextBuild 的嵌套扩展数据。"""
        build = ContextBuild(
            [ContextBlock("history", StabilityTier.APPEND_ONLY, (Message("user", "长文"),))],
            data={"nested": {"value": 1}},
        )
        result = await ContextBuilder(compactor=compact_characters).compact(
            build,
            role_id="npc",
            turn_id="t",
            history_count=1,
            max_prompt_chars=1,
            options={},
        )
        result.data["nested"]["value"] = 2
        self.assertEqual(build.data["nested"]["value"], 1)

    async def test_turn_strategy_processes_all_history_blocks(self):
        """重复历史来源块都按完整轮次裁剪。"""
        block = ContextBlock(
            "history",
            StabilityTier.APPEND_ONLY,
            (
                Message("user", "第一轮"),
                Message("assistant", "回答一"),
                Message("user", "第二轮"),
                Message("assistant", "回答二"),
            ),
        )
        result = await ContextBuilder(compactor=compact_turns).compact(
            ContextBuild([block, block]),
            role_id="npc",
            turn_id="t",
            history_count=4,
            max_prompt_chars=None,
            options={"max_turns": 1},
        )
        self.assertEqual(len(result.blocks), 2)
        for retained in result.blocks:
            self.assertEqual(
                [message.content for message in retained.messages],
                ["第二轮", "回答二"],
            )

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

    def test_compaction_rejects_invalid_result_shape(self):
        """compactor 返回错误形状时统一报压缩合同错误。"""
        request = CompactionRequest(
            role_id="npc",
            turn_id="t",
            build=ContextBuild([]),
            history_count=0,
            max_prompt_chars=None,
            options={},
        )
        with self.assertRaises(ContextCompactionError):
            validate_compaction_result(request, object())

    def test_compaction_rejects_budget_and_report_mismatch(self):
        """实际字数超预算或报告字数不一致都不能通过校验。"""
        trigger = (Message("user", "当前"),)
        request = CompactionRequest(
            role_id="npc",
            turn_id="t",
            build=ContextBuild([], trigger=trigger),
            history_count=0,
            max_prompt_chars=1,
            options={},
        )
        over_budget = CompactionResult(
            ContextBuild([], trigger=trigger),
            CompactionReport(True, "test", 2, 2),
        )
        with self.assertRaises(ContextCompactionError):
            validate_compaction_result(
                request, over_budget, max_prompt_chars=1
            )
        bad_report = CompactionResult(
            ContextBuild([], trigger=trigger),
            CompactionReport(True, "test", 2, 99),
        )
        with self.assertRaises(ContextCompactionError):
            validate_compaction_result(request, bad_report)

    def test_compaction_rejects_trigger_moved_from_tail(self):
        """trigger 内容不变但离开消息尾部同样违反压缩不变量。"""
        trigger = (Message("user", "当前"),)

        class MovedBuild(ContextBuild):
            """把 trigger 移到消息开头的恶意结果。"""

            @property
            def messages(self):
                """返回 trigger 在前的消息序列。"""
                return list(self.trigger) + [
                    message for block in self.blocks for message in block.messages
                ]

        request = CompactionRequest(
            role_id="npc",
            turn_id="t",
            build=ContextBuild([], trigger=trigger),
            history_count=0,
            max_prompt_chars=None,
            options={},
        )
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
        with self.assertRaises(ContextCompactionError):
            validate_compaction_result(request, moved)

    async def test_async_strategy_and_invalid_trigger_are_handled(self):
        """支持异步策略，并拒绝改写当前 trigger。"""
        trigger = (Message("user", "当前"),)
        build = ContextBuild([], trigger=trigger)

        async def compact(request):
            """返回错误改写 trigger 的压缩结果。"""
            changed = ContextBuild(
                [],
                trigger=(Message("user", "改写"),),
            )
            report = CompactionReport(True, "async", 2, 2)
            return CompactionResult(changed, report)

        with self.assertRaises(ContextCompactionError):
            await ContextBuilder(compactor=compact).compact(
                build,
                role_id="npc",
                turn_id="t",
                history_count=0,
                max_prompt_chars=None,
                options={},
            )


class JsonRoleStoreTest(unittest.TestCase):
    """JSON 角色存档的安全与版本边界。"""

    def test_rejects_unsafe_role_ids(self):
        """拒绝路径穿越形式的安全键。"""
        with tempfile.TemporaryDirectory() as directory:
            store = JsonRoleStore(Path(directory))
            with self.assertRaises(StoreKeyError):
                store.save("../escape", [])
            with self.assertRaises(StoreKeyError):
                store.load("a/b")

    def test_rejects_windows_reserved_and_trailing_dot_keys(self):
        """拒绝 Windows 设备名与尾点别名。"""
        with tempfile.TemporaryDirectory() as directory:
            store = JsonRoleStore(Path(directory))
            for role_id in ("CON", "nul.json", "name."):
                with self.subTest(role_id=role_id):
                    with self.assertRaises(StoreKeyError):
                        store.save(role_id, [])

    def test_missing_or_duplicate_seq_is_rejected(self):
        """当前版本历史必须带严格递增的知识序号。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "x.json"
            store = JsonRoleStore(Path(directory))
            atomic_write_json(
                path,
                {
                    "version": 7,
                    "history": [{"kind": "observation", "payload": {}}],
                },
            )
            with self.assertRaises(ValueError):
                store.load("x")
            atomic_write_json(
                path,
                {
                    "version": 7,
                    "history": [
                        {"kind": "observation", "payload": {}, "seq": 1},
                        {"kind": "dialogue", "payload": {}, "seq": 1},
                    ],
                },
            )
            with self.assertRaises(ValueError):
                store.load("x")

    def test_failed_replace_preserves_previous_snapshot(self):
        """原子替换失败时旧存档仍可完整读取。"""
        with tempfile.TemporaryDirectory() as directory:
            store = JsonRoleStore(Path(directory))
            store.save(
                "x",
                [HistoryEntry("observation", {"text": "旧"}, seq=1)],
            )
            with patch(
                "conversation.role.store.json_file.os.replace",
                side_effect=OSError("disk full"),
            ):
                with self.assertRaises(OSError):
                    store.save(
                        "x",
                        [HistoryEntry("observation", {"text": "新"}, seq=2)],
                    )
            self.assertEqual(store.load("x").history[0].payload["text"], "旧")

    def test_delete_and_list_ids(self):
        """删除与列举角色存档。"""
        with tempfile.TemporaryDirectory() as directory:
            store = JsonRoleStore(Path(directory))
            store.save("b", [HistoryEntry("observation", {"text": "b"})])
            store.save("a", [HistoryEntry("observation", {"text": "a"})])

            self.assertEqual(store.list_ids(), ("a", "b"))
            self.assertTrue(store.delete("a"))
            self.assertEqual(store.list_ids(), ("b",))
            self.assertFalse(store.delete("a"))

    def test_newer_record_version_is_rejected(self):
        """拒绝未来版本的存档记录。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "future.json"
            atomic_write_json(
                path,
                {"version": 999, "history": []},
            )
            store = JsonRoleStore(Path(directory))
            with self.assertRaises(ValueError):
                store.load("future")

    def test_legacy_record_version_is_rejected(self):
        """旧 Message 格式不再隐式进入当前历史读取路径。"""
        with tempfile.TemporaryDirectory() as directory:
            atomic_write_json(
                Path(directory) / "legacy.json",
                {
                    "version": 5,
                    "history": [{"role": "user", "content": "旧消息"}],
                },
            )
            store = JsonRoleStore(Path(directory))
            with self.assertRaisesRegex(ValueError, "不支持角色存档版本 5"):
                store.load("legacy")

    def test_roundtrip_keeps_history_shape(self):
        """存档往返保留历史类型、开放载荷与来源。"""
        with tempfile.TemporaryDirectory() as directory:
            store = JsonRoleStore(Path(directory))
            store.save(
                "x",
                [
                    HistoryEntry(
                        "observation", {"text": "问"}, source_id="player", seq=1
                    ),
                    HistoryEntry(
                        "dialogue", {"say": "答"}, source_id="x", seq=2
                    ),
                ],
            )
            record = store.load("x")
            self.assertEqual(
                [(entry.kind, entry.payload) for entry in record.history],
                [("observation", {"text": "问"}), ("dialogue", {"say": "答"})],
            )
            self.assertEqual(record.history[0].source_id, "player")
            self.assertEqual([entry.seq for entry in record.history], [1, 2])
