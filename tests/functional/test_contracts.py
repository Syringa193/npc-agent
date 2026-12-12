"""合同与静态结构测试：拓扑、输入、效果与响应 schema。"""


import ast
from dataclasses import dataclass
import json
import pathlib
import unittest

import time

from conversation.actions import ActionRegistry, DataclassActionCodec
from conversation.activation import ActivationScore, threshold_activation
from conversation.activation.chain import merge_activation_decision
from conversation.effects import EffectRegistry, GenericEffectCodec
from conversation.meeting.meeting_record import action_data, act_payload, build_act
from conversation.meeting.meeting_scope import MeetingScope
from conversation.meeting.meeting_types import MeetingAct, MeetingLimits
from conversation.meeting.meeting_policy import MeetingPolicy
from conversation.graph import GraphScope
from conversation.graph.edges import Edge, EdgeSet
from conversation.graph.topology import GraphTopology
from conversation.role.store.record_contract import (
    AUDIT_KINDS,
    RECORD_KINDS,
)
from conversation.role.hooks.hook_bus import HookBus
from conversation.response_parse import DefaultResponseParser
from conversation.role.types import (
    HistoryEntry,
    Record,
    RecordCategory,
    ResponseParseError,
    RolePatch,
    RoleUpdate,
    RoleView,
)
from conversation.runtime.recovery import (
    fold_action_outbox,
    fold_effect_outbox,
    incomplete_turns,
    outbox_effects,
    project_turn_ledger,
)
from conversation.turn_events import RolePatchCommitted
from conversation.types import (
    Activation,
    ActivationContext,
    ActivationDecision,
    Effect,
    EffectResult,
)
from inbound import BroadcastAdapter, EngineEvent, GroupRouter, direct_event, group_resolver
from tests.support.roles import make_card


class EdgeSetTest(unittest.TestCase):
    """边集的增删与通配查询。"""

    def test_add_remove_and_wildcard(self):
        """精确边与通配边的查询、删除行为。"""
        edges = EdgeSet()
        edges.add_edge(Edge("a", "b"))
        self.assertIsNotNone(edges.edge("a", "b"))
        self.assertIsNone(edges.edge("a", "c"))
        edges.add_edge(Edge("a", "*"))
        self.assertIsNotNone(edges.edge("a", "c"))
        self.assertTrue(edges.remove_edge("a", "b"))
        self.assertFalse(edges.remove_edge("a", "b"))


class TopologyTest(unittest.TestCase):
    """静态拓扑的成员、边与快照。"""


    def test_wildcard_expands_to_current_members(self):
        """通配边展开为当前成员，显式自环与未知目标被过滤。"""
        topology = GraphTopology()
        for role_id in ("a", "b", "c"):
            topology.add_member(role_id)
        topology.edges.add_edge(Edge("a", "*"))
        topology.edges.add_edge(Edge("a", "a"))
        topology.edges.add_edge(Edge("a", "missing"))
        topology.edges.add_edge(Edge("a", "b"))
        targets = [edge.target_id for edge in topology.out_edges("a")]
        self.assertEqual(targets, ["b", "c"])


class GraphScopeTest(unittest.TestCase):
    """图作用域的成员、默认全连接与定向剪边。"""

    def test_scope_defaults_to_complete_graph_and_tracks_members(self):
        """新成员自动获得双向边；移除成员后相关边消失。"""
        scope = GraphScope(["a", "b"])
        self.assertTrue(scope.allows("a", "b"))
        self.assertFalse(scope.allows("a", "a"))
        scope.add_member("c")
        self.assertTrue(scope.allows("a", "c"))
        self.assertEqual(len(scope.edges()), 6)
        scope.remove_member("b")
        self.assertFalse(scope.contains("b"))
        self.assertFalse(scope.allows("a", "b"))
        self.assertEqual(scope.edges(), (("a", "c"), ("c", "a")))
        scope.cut("a", "c")
        self.assertFalse(scope.allows("a", "c"))
        self.assertTrue(scope.allows("c", "a"))
        scope.restore("a", "c")
        self.assertTrue(scope.allows("a", "c"))



class InputAdapterTest(unittest.TestCase):
    """适配器只处理投递，内容与插件语义保留在 Effect.data。"""

    def test_direct_event_preserves_open_data(self):
        """直接事件生成 perceive Effect，并显式使用 user 呈现。"""
        payload = {"text": "你好", "custom": {"volume": 3}}
        event = direct_event("a", payload, source_id="player")
        self.assertEqual(event.target_id, "a")
        self.assertEqual(event.kind, "perceive")
        self.assertEqual(event.message_role, "user")
        self.assertEqual(event.activation, Activation.FORCE)
        self.assertFalse(event.preempt)
        self.assertEqual(event.data, payload)
        self.assertTrue(
            direct_event("a", payload, preempt=True).preempt
        )

    def test_broadcast_forwards_preempt_and_rejects_auto_preempt(self):
        """广播透传 FORCE+preempt；AUTO+preempt 在构造 Effect 时 fail-fast。"""
        adapter = BroadcastAdapter(lambda event: ["a"])
        effect = adapter.adapt(
            EngineEvent(activation=Activation.FORCE, preempt=True)
        )[0]
        self.assertIs(effect.activation, Activation.FORCE)
        self.assertTrue(effect.preempt)
        with self.assertRaises(ValueError):
            adapter.adapt(
                EngineEvent(activation=Activation.AUTO, preempt=True)
            )

    def test_broadcast_expands_and_excludes_source(self):
        """广播按 resolver 展开；exclude_source 跳过发起者；载荷透传。"""
        adapter = BroadcastAdapter(
            group_resolver({"square": ["a", "b"]}), exclude_source=True
        )
        events = adapter.adapt(
            EngineEvent(
                source_id="b",
                payload={"text": "发生了一件事", "urgent": True},
                audience="square",
            )
        )
        self.assertEqual([event.target_id for event in events], ["a"])
        self.assertEqual(events[0].data["urgent"], True)
        resolver = group_resolver({"square": ["a", "b"]}, default=["c"])
        self.assertEqual(
            resolver(EngineEvent(source_id="world", audience="d")), ["d"]
        )
        self.assertEqual(
            resolver(EngineEvent(source_id="world", audience=None)), ["c"]
        )

    def test_group_router_resolver_reflects_dynamic_membership(self):
        """GroupRouter.resolver 与静态 group_resolver 同源，且运行期增删立即生效。"""
        router = GroupRouter()
        router.add_group("room", ["b", "a"])
        resolve = router.resolver(default=["c"])
        self.assertEqual(resolve(EngineEvent(audience="room")), ["a", "b"])
        router.join("room", "d")
        self.assertEqual(resolve(EngineEvent(audience="room")), ["a", "b", "d"])
        router.leave("room", "a")
        self.assertEqual(resolve(EngineEvent(audience="room")), ["b", "d"])
        self.assertEqual(resolve(EngineEvent(audience=None)), ["c"])
        self.assertEqual(resolve(EngineEvent(audience="solo")), ["solo"])
        self.assertEqual(
            group_resolver({"room": ["b", "a"]})(EngineEvent(audience="room")),
            ["a", "b"],
        )

    def test_broadcast_message_role_is_explicit(self):
        """广播默认 system，输入方可显式改为 user。"""
        adapter = BroadcastAdapter(lambda event: ["a", "b"])
        ambient = adapter.adapt(
            EngineEvent(source_id="world", payload={"text": "变化"})
        )
        direct = adapter.adapt(
            EngineEvent(
                source_id="player",
                payload={"text": "大家好"},
                audience="village",
                message_role="user",
            )
        )
        self.assertEqual([event.message_role for event in ambient], ["system", "system"])
        self.assertEqual([event.message_role for event in direct], ["user", "user"])



class EffectContractTest(unittest.IsolatedAsyncioTestCase):
    """Effect 数据合同与注册表。"""

    def test_effect_has_only_control_fields_and_open_data(self):
        """Effect 不再携带 text/event 等内容快捷字段。"""
        effect = Effect(
            "game",
            "blacksmith",
            "ping",
            data={"text": "hi", "custom": 1},
        )
        self.assertEqual(effect.data["custom"], 1)
        self.assertIs(effect.activation, Activation.NEVER)
        self.assertEqual(effect.message_role, "system")
        self.assertFalse(hasattr(effect, "text"))
        self.assertFalse(hasattr(effect, "event"))
        with self.assertRaises(TypeError):
            Effect("game", "blacksmith", "ping", activation=None)
        with self.assertRaises(ValueError):
            Effect("game", "blacksmith", "ping", message_role="assistant")

    def test_effect_codec_activation_is_tri_state(self):
        """模型效果使用 activation 三态；默认 NEVER，且不能声明 FORCE。"""
        registry = EffectRegistry()
        registry.register(
            "speech",
            lambda node, effect: EffectResult(False),
            declarable=True,
        )
        parser = DefaultResponseParser()
        response = parser.parse(
            '{"say": "x", "actions": [], "effects": ['
            '{"kind": "speech", "target": "b", "activation": "auto",'
            ' "message_role": "user", "text": "hi"}]}'
        )
        effect = registry.parse_declarable("speech", response.effects[0])
        self.assertIs(effect.activation, Activation.AUTO)
        self.assertEqual(effect.kind, "speech")
        self.assertEqual(effect.message_role, "user")

        response = parser.parse(
            '{"say": null, "actions": [], "effects": ['
            '{"kind": "speech", "target": "b"}]}'
        )
        effect = registry.parse_declarable("speech", response.effects[0])
        self.assertIs(effect.activation, Activation.NEVER)

        for invalid in ("force", True):
            response = parser.parse(
                json.dumps(
                    {
                        "say": None,
                        "actions": [],
                        "effects": [
                            {
                                "kind": "speech",
                                "target": "b",
                                "activation": invalid,
                            }
                        ],
                    }
                )
            )
            with self.assertRaises(ValueError):
                registry.parse_declarable("speech", response.effects[0])

        with self.assertRaises(ValueError):
            GenericEffectCodec().parse(
                {"kind": "speech", "target": "b", "data": []}
            )

    def test_action_and_effect_codecs_own_field_shapes(self):
        """动作可解析非字符串字段，效果可使用专属 codec。"""

        @dataclass(frozen=True)
        class Stride:
            """带整数步数的测试动作。"""

            target: str
            steps: int

        class MoveCodec:
            """把 steps 解析进效果 data 的测试 codec。"""

            def parse(self, item):
                """解析移动效果。"""
                return Effect(
                    "test",
                    item["target"],
                    "move",
                    data={"steps": item["steps"]},
                )

            def schema(self):
                """返回整数 steps schema。"""
                return {
                    "type": "object",
                    "properties": {"steps": {"type": "integer"}},
                }

        actions = ActionRegistry()
        actions.register("stride", DataclassActionCodec(Stride))
        effects = EffectRegistry()
        effects.register(
            "move",
            lambda node, effect: EffectResult(False),
            declarable=True,
            codec=MoveCodec(),
        )
        response = DefaultResponseParser().parse(
            json.dumps(
                {
                    "say": None,
                    "actions": [{"type": "stride", "target": "gate", "steps": 3}],
                    "effects": [{"kind": "move", "target": "b", "steps": 2}],
                }
            )
        )
        self.assertEqual(actions.parse(response.actions[0]).steps, 3)
        effect = effects.parse_declarable("move", response.effects[0])
        self.assertEqual(effect.data["steps"], 2)
        self.assertEqual(
            effects.schemas()["move"]["properties"]["steps"]["type"],
            "integer",
        )


class ActivationDecisionTest(unittest.IsolatedAsyncioTestCase):
    """激活裁决只暴露固定结论；阈值策略在内部换算分数。"""

    @staticmethod
    def _context() -> ActivationContext:
        """构造一个带最小角色视图的激活上下文。"""
        return ActivationContext(
            trigger=Effect("game", "x", "perceive"),
            role=RoleView(
                card=make_card("x"), configs={}, speech_count=0
            ),
        )

    def test_decision_is_typed(self):
        """激活结论与原因做类型校验，不再携带强度。"""
        decision = ActivationDecision(True, reason="urgent")
        self.assertTrue(decision.activate)
        self.assertEqual(decision.reason, "urgent")
        with self.assertRaises(TypeError):
            ActivationDecision(1)
        with self.assertRaises(TypeError):
            ActivationDecision(True, reason=1)

    def test_merge_keeps_deny_and_prefers_reason(self):
        """链聚合中否决优先；允许时保留带原因的一方。"""
        bare = ActivationDecision(True)
        allow = ActivationDecision(True, reason="allow")
        deny = ActivationDecision(False, reason="deny")
        self.assertIs(merge_activation_decision(bare, allow), allow)
        self.assertIs(merge_activation_decision(allow, bare), allow)
        self.assertIs(merge_activation_decision(allow, deny), deny)
        self.assertIs(merge_activation_decision(deny, allow), deny)

    async def test_threshold_maps_scores_to_fixed_decision(self):
        """阈值策略对外只返回激活结论与原因，不暴露分数。"""
        context = self._context()
        below = await threshold_activation(
            lambda _: 0.2,
            lambda _: ActivationScore(0.3, "topic"),
            activate_threshold=0.6,
        )(context)
        self.assertFalse(below.activate)

        above = await threshold_activation(
            lambda _: 0.4,
            lambda _: 0.3,
            activate_threshold=0.6,
        )(context)
        self.assertTrue(above.activate)

    def test_threshold_configuration_is_validated(self):
        """评分值必须是有限数字；非法配置直接拒绝。"""
        with self.assertRaises(TypeError):
            ActivationScore(True)
        with self.assertRaises(ValueError):
            ActivationScore(float("nan"))
        with self.assertRaises(TypeError):
            threshold_activation(activate_threshold="0.5")
        with self.assertRaises(TypeError):
            threshold_activation(queued_threshold=0.9)

    def test_effect_preempt_requires_force(self):
        """抢占修饰只属于 FORCE，不能与 AUTO/NEVER 组合。"""
        with self.assertRaises(ValueError):
            Effect("a", "b", "perceive", activation=Activation.AUTO, preempt=True)
        with self.assertRaises(ValueError):
            Effect("a", "b", "perceive", activation=Activation.NEVER, preempt=True)
        with self.assertRaises(TypeError):
            Effect("a", "b", "perceive", activation=Activation.FORCE, preempt=1)
        effect = Effect(
            "a", "b", "perceive", activation=Activation.FORCE, preempt=True
        )
        self.assertTrue(effect.preempt)


class ResponseSchemaTest(unittest.TestCase):
    """默认提示词 schema 与格式解析、Runtime 解析器 保持一致。"""

    def test_schema_requires_action_type_and_keeps_effect_items_opaque(self):
        """动作项只强制 type 判别字段，具体字段仍由动作 codec 拥有；效果项保持开放。"""
        @dataclass
        class Wave:
            """带目标的测试动作。"""

            target: str

        actions = ActionRegistry()
        actions.register("wave", DataclassActionCodec(Wave))
        effects = EffectRegistry()
        effects.register(
            "note",
            lambda node, effect: EffectResult(False),
            declarable=True,
        )
        parser = DefaultResponseParser()
        schema = parser.schema([])
        action_items = schema["properties"]["actions"]["items"]
        self.assertEqual(action_items["type"], "object")
        self.assertEqual(action_items["required"], ["type"])
        self.assertEqual(
            action_items["properties"]["type"],
            {"type": "string", "minLength": 1},
        )
        self.assertTrue(action_items["additionalProperties"])
        self.assertEqual(
            schema["properties"]["effects"]["items"], {"type": "object"}
        )

        response = parser.parse(
            json.dumps(
                {
                    "say": "x",
                    "actions": [{"type": "wave", "target": "gate"}],
                    "effects": [{"kind": "note", "target": "elder"}],
                }
            )
        )
        self.assertEqual(actions.parse(response.actions[0]).target, "gate")
        self.assertEqual(
            effects.parse_declarable("note", response.effects[0]).target_id,
            "elder",
        )

    def test_parser_rejects_actions_without_type(self):
        """动作缺少 type 判别字段时按解析失败降级，而不是放进 runtime 中止回合。"""
        parser = DefaultResponseParser()
        with self.assertRaises(ResponseParseError):
            parser.parse(
                json.dumps(
                    {
                        "say": "x",
                        "actions": [{"emote": {"name": "惊讶"}}],
                    }
                )
            )

    def test_parser_rejects_schema_invalid_shapes(self):
        """缺失必填字段、显式 null 数组与非法工具 id 均被拒绝。"""
        parser = DefaultResponseParser()
        invalid = (
            {"actions": []},
            {"say": None},
            {"say": None, "actions": None},
            {"say": None, "actions": [], "effects": None},
            {
                "say": None,
                "actions": [],
                "tools": [{"name": "ping", "arguments": {}, "call_id": 1}],
            },
        )
        for payload in invalid:
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    parser.parse(json.dumps(payload))



class MeetingActProjectionTest(unittest.TestCase):
    """会议行为投影的深拷贝边界。"""

    def test_action_and_payload_copies_nested_data(self):
        """动作摘要与收件载荷不能共享嵌套字典。"""
        action = {"nested": {"value": 1}}
        summary = action_data(action)
        action["nested"]["value"] = 2
        self.assertEqual(summary["nested"]["value"], 1)

        act = MeetingAct(
            "act:1",
            "meeting:1",
            "turn:1",
            1,
            1,
            "blacksmith",
            "action",
            None,
            ("blacksmith", "elder"),
            ("blacksmith", "elder"),
            (summary,),
        )
        payload = act_payload(act, True)
        payload["actions"][0]["nested"]["value"] = 3
        self.assertEqual(act.actions[0]["nested"]["value"], 1)

        scope = MeetingScope(
            meeting_id="meeting:1",
            topic="test",
            members=("blacksmith", "elder"),
            limits=MeetingLimits(),
            policy=MeetingPolicy(),
            token="token",
            deadline=time.monotonic() + 1,
        )
        scope.current_act_id = "act:1"
        scope.current_audience = scope.members
        scope.current_visible_to = scope.members
        event = RolePatchCommitted(
            role_id="blacksmith",
            turn_id="turn:1",
            patch=RolePatch(
                updates=(
                    RoleUpdate(
                        "history",
                        (HistoryEntry("speech", {"text": None}, relation="self"),),
                    ),
                )
            ),
            trigger=Effect("game", "blacksmith", "perceive"),
            knowledge_upto=1,
        )
        actions = ({"nested": {"value": 1}},)
        built = build_act(scope, event, actions)
        actions[0]["nested"]["value"] = 2
        self.assertEqual(built.kind, "action")
        self.assertEqual(built.actions[0]["nested"]["value"], 1)


class HookBusTest(unittest.IsolatedAsyncioTestCase):
    """钩子注册表在事件发行期间的快照语义。"""

    async def test_observe_uses_registration_snapshot(self):
        """退订不跳过当前事件，新订阅不接收当前事件。"""
        bus = HookBus()
        calls = []
        added = False

        def late(payload):
            """记录后注册的观察者。"""
            calls.append("late")

        def first(payload):
            """退订第二个观察者并注册一个新观察者。"""
            nonlocal added
            calls.append("first")
            unsubscribe_second()
            if not added:
                bus.on_observe("event", late)
                added = True

        def second(payload):
            """记录第二个观察者。"""
            calls.append("second")

        bus.on_observe("event", first)
        unsubscribe_second = bus.on_observe("event", second)
        await bus.observe("event", None)
        self.assertEqual(calls, ["first", "second"])
        calls.clear()
        await bus.observe("event", None)
        self.assertEqual(calls, ["first", "late"])

def _written_kinds() -> set[str]:
    """静态扫描生产代码，收集所有写入记录流的 kind 字面量。"""
    root = pathlib.Path(__file__).resolve().parents[2]
    writer_names = {"_append_record", "_record", "_record_effect", "record"}
    store_attrs = {"_records", "_store", "records", "store"}
    kinds: set[str] = set()
    for dirname in (
        "conversation", "pipeline", "studio", "outbound", "inbound", "interfaces"
    ):
        for path in (root / dirname).rglob("*.py"):
            if "tests" in path.parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    func = node.func
                    name = (
                        func.attr
                        if isinstance(func, ast.Attribute)
                        else getattr(func, "id", "")
                    )
                    first = node.args[0] if node.args else None
                    is_str = (
                        isinstance(first, ast.Constant)
                        and isinstance(first.value, str)
                    )
                    if name in writer_names and is_str:
                        kinds.add(first.value)
                    elif (
                        name == "append"
                        and isinstance(func, ast.Attribute)
                        and is_str
                    ):
                        value = func.value
                        vname = (
                            value.attr
                            if isinstance(value, ast.Attribute)
                            else getattr(value, "id", "")
                        )
                        if vname in store_attrs:
                            kinds.add(first.value)
                if (
                    path.name == "role_store.py"
                    and isinstance(node, ast.Tuple)
                    and node.elts
                    and isinstance(node.elts[0], ast.Constant)
                    and isinstance(node.elts[0].value, str)
                ):
                    kinds.add(node.elts[0].value)
    return kinds


class RecordContractTest(unittest.TestCase):
    """记录配对规范：kind 登记、写读分类与状态往返。"""

    def test_registry_consistency(self):
        """每个登记项的 kind/domain/category/writer/reader 都合法。"""
        domains = {"role", "runtime", "agent", "outbound", "meeting", "studio"}
        for kind, item in RECORD_KINDS.items():
            self.assertEqual(item.kind, kind)
            self.assertIn(item.domain, domains)
            self.assertIsInstance(item.category, RecordCategory)
            self.assertTrue(item.writer)
            self.assertTrue(item.reader)

    def test_every_written_kind_is_registered(self):
        """生产代码写出的每个 kind 都必须在注册表登记。"""
        missing = _written_kinds() - set(RECORD_KINDS)
        self.assertEqual(missing, set(), f"未登记的记录 kind: {missing}")

    def test_recovery_consumes_no_audit_kind(self):
        """恢复投影不得消费 AUDIT kind（审计只泛读，不参与状态重建）。"""
        root = pathlib.Path(__file__).resolve().parents[2]
        source = (
            root / "conversation" / "runtime" / "recovery.py"
        ).read_text(encoding="utf-8")
        for kind in AUDIT_KINDS:
            self.assertNotIn(f'"{kind}"', source, f"恢复投影消费了审计 kind: {kind}")

    def test_effect_outbox_roundtrip_carries_payload(self):
        """effect_intent 的载荷能重建 Effect；receipt 落地后清空 outbox。"""
        intent = Record(1, "effect_intent", {
            "role_id": "b",
            "source_id": "a",
            "kind": "perceive",
            "turn_id": "t1",
            "trace_id": "tr",
            "idempotency_key": "k1",
            "effect": {
                "source_id": "a",
                "target_id": "b",
                "kind": "perceive",
                "data": {"text": "hi"},
                "message_role": "user",
                "activation": Activation.FORCE.value,
                "preempt": True,
                "reason": "",
                "meta": {"trace_id": "tr"},
                "idempotency_key": "k1",
            },
        })
        effects = outbox_effects(fold_effect_outbox([intent]))
        self.assertEqual(len(effects), 1)
        rebuilt = effects[0].effect
        self.assertIsNotNone(rebuilt)
        self.assertEqual(rebuilt.target_id, "b")
        self.assertEqual(rebuilt.data["text"], "hi")
        self.assertIs(rebuilt.activation, Activation.FORCE)
        self.assertTrue(rebuilt.preempt)
        receipt = Record(2, "effect_receipt", {
            "idempotency_key": "k1", "accepted": True, "reason": "",
        })
        self.assertEqual(fold_effect_outbox([intent, receipt]), {})

    def test_action_outbox_roundtrip(self):
        """action_intent 无 result 时留在 outbox，result 落地后清空。"""
        intent = Record(1, "action_intent", {
            "role_id": "a", "turn_id": "t1", "action_id": "t1:step:0:action:0",
            "action_type": "Say", "action": {"text": "hello"},
        })
        actions = fold_action_outbox([intent])
        self.assertIn("t1:step:0:action:0", actions)
        result = Record(2, "action_result", {
            "action_id": "t1:step:0:action:0", "ok": True,
        })
        self.assertEqual(fold_action_outbox([intent, result]), {})

    def test_turn_ledger_terminal_clears_open_turn(self):
        """turn_started 打开账本，role_patch_committed 标记提交，终态清空。"""
        records = [
            Record(1, "turn_started", {
                "role_id": "a", "turn_id": "t1", "trigger": {},
                "observation_seq": 0, "required": False, "meta": {},
            }),
            Record(2, "role_patch_committed", {
                "role_id": "a", "turn_id": "t1", "step": 0,
            }),
        ]
        states = project_turn_ledger(records)
        turns = incomplete_turns(states)
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0].status, "started_postcommit")
        self.assertEqual(turns[0].steps_committed, 1)
        terminal = Record(3, "turn_completed", {
            "role_id": "a", "turn_id": "t1", "steps_committed": 1,
        })
        states = project_turn_ledger([*records, terminal])
        self.assertEqual(incomplete_turns(states), [])

    def test_pending_restores_as_incomplete_work(self):
        """activation_pending 恢复为未完成意图，cleared 后消失。"""
        pending = Record(1, "activation_pending", {
            "role_id": "a", "trigger": {}, "observation_seq": 5,
            "required": True, "meta": {},
        })
        turns = incomplete_turns(project_turn_ledger([pending]))
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0].status, "pending")
        self.assertTrue(turns[0].required)
        cleared = Record(2, "activation_pending_cleared", {
            "role_id": "a", "reason": "released",
        })
        self.assertEqual(
            incomplete_turns(project_turn_ledger([pending, cleared])), []
        )
