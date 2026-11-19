"""钩子：三类语义、边界/角色钩子分离、PluginAPI 退订跟踪。"""

import unittest

from npc_agent.conversation.plugins.gates import GateChain
from npc_agent.conversation.plugins.types import ActivationContext
from npc_agent.conversation.role.hooks import RoleHooks
from npc_agent.interfaces import BoundaryHooks
from npc_agent.conversation.plugins.api import PluginAPI
from npc_agent.shared.events import EventStream
from npc_agent.shared.hook_bus import HookBus
from npc_agent.shared.inputs import EventKind, PerceivedEvent
from npc_agent.shared.turn import TurnCompleted


class HookSemanticsTest(unittest.IsolatedAsyncioTestCase):
    async def test_observe_fail_open(self):
        bus = HookBus()
        seen = []

        async def bad(event):
            raise RuntimeError("boom")

        async def good(event):
            seen.append(event)

        bus.on_observe("x", bad)
        bus.on_observe("x", good)
        await bus.observe("x", 1)  # 坏 handler 不拖垮好的
        self.assertEqual(seen, [1])

    async def test_transform_chained(self):
        bus = HookBus()
        bus.on_transform("t", lambda v: v + 1)
        bus.on_transform("t", lambda v: v * 2)
        self.assertEqual(await bus.transform("t", 1), 4)

    async def test_gate_fail_closed(self):
        bus = HookBus()
        bus.on_gate("g", lambda v: True)
        bus.on_gate("g", lambda v: False)
        self.assertFalse(await bus.gate("g", None))
        bus2 = HookBus()

        async def broken(v):
            raise RuntimeError("boom")

        bus2.on_gate("g", broken)
        self.assertFalse(await bus2.gate("g", None))  # 异常视为否决


class HookLayerSeparationTest(unittest.IsolatedAsyncioTestCase):
    async def test_boundary_and_role_hooks_are_independent(self):
        boundary = BoundaryHooks()
        role_hooks = RoleHooks()
        boundary_seen, role_seen = [], []

        boundary.on_event_received(lambda event: boundary_seen.append(event))
        role_hooks.on_before_parse(lambda raw: role_seen.append(raw))

        event = PerceivedEvent("x", EventKind.HEARD_SPEECH, "hi")
        self.assertTrue(await boundary.event_received(event))
        self.assertEqual(boundary_seen, [event])
        self.assertEqual(role_seen, [])

    async def test_activation_policy_chain(self):
        chain = GateChain()
        chain.register(lambda context: True)
        chain.register(lambda context: False)
        event = PerceivedEvent("x", EventKind.HEARD_SPEECH, "hi")
        self.assertFalse(
            await chain.gate(ActivationContext("x", event, object()))
        )

    async def test_role_hooks_parent_and_child_chain(self):
        parent = RoleHooks()
        child = RoleHooks(parent)
        seen = []
        parent.on_after_parse(lambda response: seen.append("parent"))
        child.on_after_parse(lambda response: seen.append("child"))
        await child.after_parse(object())
        self.assertEqual(seen, ["child", "parent"])

    async def test_event_stream_is_observation_only(self):
        events = EventStream()
        seen = []
        events.on_event(TurnCompleted, lambda e: seen.append(e))
        await events.emit(TurnCompleted("x", None))
        self.assertEqual(len(seen), 1)


class PluginAPITrackingTest(unittest.IsolatedAsyncioTestCase):
    async def test_event_subscription_tracked_and_closed(self):
        events = EventStream()
        api = PluginAPI(events=events)
        seen = []
        api.on_event(TurnCompleted, lambda e: seen.append(e))
        await events.emit(TurnCompleted("x", None))
        self.assertEqual(len(seen), 1)
        api.close()  # 退订
        await events.emit(TurnCompleted("x", None))
        self.assertEqual(len(seen), 1)  # 不再收到


if __name__ == "__main__":
    unittest.main()
