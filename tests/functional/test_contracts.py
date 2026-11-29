"""合同与静态结构测试：拓扑、输入、效果与响应 schema。"""


from dataclasses import dataclass
import json
import unittest

import time

from conversation.actions import ActionRegistry, DataclassActionCodec
from conversation.effects import EffectRegistry
from conversation.extension.meeting.acts import action_data, act_payload, build_act
from conversation.extension.meeting.scope import MeetingScope
from conversation.extension.meeting.types import MeetingAct, MeetingLimits, MeetingPolicy
from conversation.graph import Edge, EdgeSet, GraphScope, GraphTopology
from conversation.role.hooks.hook_bus import HookBus
from conversation.role.agent.response_parse import DefaultResponseParse
from conversation.role.types import HistoryEntry, RolePatch
from conversation.turn_events import HistoryCommitted
from conversation.types import (
    Activation,
    Effect,
    EffectResult,
)
from inbound import BroadcastAdapter, EngineEvent, direct_event, group_resolver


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
    """适配器只处理投递，内容与插件语义保留在 payload。"""

    def test_direct_event_preserves_open_payload(self):
        """直接事件保留任意载荷，并显式使用 user 呈现。"""
        payload = {"text": "你好", "custom": {"volume": 3}}
        event = direct_event("a", payload, source_id="player")
        self.assertEqual(event.role_id, "a")
        self.assertEqual(event.message_role, "user")
        self.assertEqual(event.activation, Activation.FORCE)
        self.assertEqual(event.payload, payload)
        self.assertFalse(hasattr(event, "kind"))
        self.assertFalse(hasattr(event, "description"))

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
        self.assertEqual([event.role_id for event in events], ["a"])
        self.assertEqual(events[0].payload["urgent"], True)
        resolver = group_resolver({"square": ["a", "b"]}, default=["c"])
        self.assertEqual(
            resolver(EngineEvent(source_id="world", audience="d")), ["d"]
        )
        self.assertEqual(
            resolver(EngineEvent(source_id="world", audience=None)), ["c"]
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
        parser = DefaultResponseParse()
        response = parser.parse(
            '{"version": 1, "say": "x", "actions": [], "effects": ['
            '{"kind": "speech", "target": "b", "activation": "auto",'
            ' "message_role": "user", "text": "hi"}]}'
        )
        effect = registry.parse_declarable("speech", response.effects[0])
        self.assertIs(effect.activation, Activation.AUTO)
        self.assertEqual(effect.kind, "speech")
        self.assertEqual(effect.message_role, "user")

        response = parser.parse(
            '{"version": 1, "say": null, "actions": [], "effects": ['
            '{"kind": "speech", "target": "b"}]}'
        )
        effect = registry.parse_declarable("speech", response.effects[0])
        self.assertIs(effect.activation, Activation.NEVER)

        for invalid in ("force", True):
            response = parser.parse(
                json.dumps(
                    {
                        "version": 1,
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
        response = DefaultResponseParse().parse(
            json.dumps(
                {
                    "version": 1,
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



class ResponseSchemaTest(unittest.TestCase):
    """默认提示词 schema 与格式解析、Runtime 解析器 保持一致。"""

    def test_schema_produces_flat_action_and_effect_items(self):
        """动作/效果 schema 不包装伪 schema 字段，示例可直接解析。"""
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
        parser = DefaultResponseParse()
        schema = parser.schema(actions.schemas(), effects.schemas(), {}, [])
        action_item = schema["properties"]["actions"]["items"]["anyOf"][0]
        effect_item = schema["properties"]["effects"]["items"]["anyOf"][0]
        self.assertIn("type", action_item["required"])
        self.assertIn("target", action_item["required"])
        self.assertNotIn("schema", action_item["properties"])
        self.assertEqual(effect_item["properties"]["kind"]["const"], "note")

        response = parser.parse(
            json.dumps(
                {
                    "version": 1,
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

    def test_parser_rejects_schema_invalid_shapes(self):
        """缺失必填字段、显式 null 数组与非法工具 id 均被拒绝。"""
        parser = DefaultResponseParse()
        invalid = (
            {"version": 1, "actions": []},
            {"version": 1, "say": None},
            {"version": 1, "say": None, "actions": None},
            {"version": 1, "say": None, "actions": [], "effects": None},
            {
                "version": 1,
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
        event = HistoryCommitted(
            role_id="blacksmith",
            turn_id="turn:1",
            patch=RolePatch(history=(HistoryEntry("dialogue", {"text": None}),)),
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
