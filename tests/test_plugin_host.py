"""插件宿主：默认/覆盖账本、冲突策略、相位注册。"""

import unittest

from npc_agent.conversation.plugins.gates import GateChain
from npc_agent.conversation.plugins.api import ToolRegistry
from npc_agent.conversation.plugins.host import PluginConflictError, PluginHost
from npc_agent.conversation.role.effect_registry import default_effect_registry
from npc_agent.shared.events import EventStream


class _Runtime:
    def __init__(self):
        self.builders = []
        self.role_runtime_factory = None
        self.scheduler_rule = None
        self.inbox_policy = None
        self.plugin_views = object()

    def add_graph_builder(self, builder):
        self.builders.append(builder)

        def remove():
            self.builders.remove(builder)

        return remove

    def set_role_runtime_factory(self, factory):
        previous = self.role_runtime_factory
        self.role_runtime_factory = factory
        return lambda: setattr(self, "role_runtime_factory", previous)

    def set_scheduler_rule(self, rule):
        previous = self.scheduler_rule
        self.scheduler_rule = rule
        return lambda: setattr(self, "scheduler_rule", previous)

    def set_inbox_policy(self, policy):
        previous = self.inbox_policy
        self.inbox_policy = policy
        return lambda: setattr(self, "inbox_policy", previous)


class PluginHostTest(unittest.IsolatedAsyncioTestCase):
    def _host(self):
        runtime = _Runtime()
        host = PluginHost(
            events=EventStream(),
            runtime=runtime,
            tools=ToolRegistry(),
            activation_gate=GateChain(),
            initiate_gate=GateChain(),
            effects=default_effect_registry(),
        )
        return host, runtime

    def test_defaults_and_capabilities(self):
        host, _runtime = self._host()
        caps = host.capabilities()
        self.assertEqual(caps["scheduler_rule"], "default:fifo")
        self.assertEqual(caps["graph_builders"], 0)
        self.assertEqual(caps["route_middlewares"], 0)
        self.assertEqual(caps["effect_kinds"], [])

    def test_graph_builders_compose(self):
        host, runtime = self._host()

        def first(role, topology):
            pass

        def second(role, topology):
            pass

        host.register_graph_builder(first)
        host.register_graph_builder(second)
        self.assertEqual(runtime.builders, [first, second])
        self.assertEqual(host.capabilities()["graph_builders"], 2)

    def test_route_and_delivery_phase_registration(self):
        host, _runtime = self._host()

        def route(edge, message):
            return message

        def delivery(target, message, topology):
            return None

        undo_route = host.register_route_middleware(route)
        undo_delivery = host.register_delivery_handler(object, delivery)
        self.assertEqual(host.capabilities()["route_middlewares"], 1)
        self.assertEqual(host.capabilities()["delivery_handlers"], 1)
        undo_route()
        undo_delivery()
        self.assertEqual(host.capabilities()["route_middlewares"], 0)
        self.assertEqual(host.capabilities()["delivery_handlers"], 0)

    def test_scheduler_rule_conflict(self):
        host, runtime = self._host()

        def rule_a(role_id, entries, now):
            return entries

        def rule_b(role_id, entries, now):
            return entries

        host.register_scheduler_rule(rule_a)
        self.assertIs(runtime.scheduler_rule, rule_a)
        with self.assertRaises(PluginConflictError):
            host.register_scheduler_rule(rule_b)

    def test_role_runtime_factory_conflict(self):
        host, runtime = self._host()

        def factory_a(role, rt):
            return None

        def factory_b(role, rt):
            return None

        host.register_role_runtime_factory(factory_a)
        self.assertIs(runtime.role_runtime_factory, factory_a)
        with self.assertRaises(PluginConflictError):
            host.register_role_runtime_factory(factory_b)

    def test_new_effect_kind_is_visible(self):
        host, _runtime = self._host()
        host.register_effect("poisoned", lambda role, effect: (True, ""), "中毒")
        self.assertIn("poisoned", host.capabilities()["effect_kinds"])

    def test_action_registry_is_per_instance(self):
        from dataclasses import dataclass

        @dataclass(frozen=True)
        class Cast:
            spell: str

        host_a, _ = self._host()
        host_b, _ = self._host()
        host_a.register_action("cast", Cast)
        self.assertIn("cast", host_a.capabilities()["actions"])
        self.assertNotIn("cast", host_b.capabilities()["actions"])


if __name__ == "__main__":
    unittest.main()
