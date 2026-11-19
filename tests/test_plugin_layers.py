"""插件三层归属与隔离：接口(Pipeline)/表层(runtime)/钩子(role) 各归其主。"""

import tempfile
import unittest
from pathlib import Path

from npc_agent.conversation.plugins.api import PluginAPI
from npc_agent.interfaces import InterfaceAPI
from npc_agent.conversation.role.hooks import RoleHookAPI
from npc_agent.pipeline.loader import PluginLoader


class LayerIsolationTest(unittest.TestCase):
    def test_surface_api_has_no_boundary_or_role_hooks(self):
        for name in (
            "on_event_received",
            "on_before_action_dispatch",
            "on_after_parse",
            "on_before_llm_request",
        ):
            self.assertFalse(hasattr(PluginAPI, name), name)

    def test_interface_api_has_boundary_only(self):
        self.assertTrue(hasattr(InterfaceAPI, "on_event_received"))
        self.assertTrue(hasattr(InterfaceAPI, "on_before_action_dispatch"))
        self.assertFalse(hasattr(InterfaceAPI, "register_scheduler_rule"))
        self.assertFalse(hasattr(InterfaceAPI, "on_after_parse"))

    def test_role_api_has_inner_hooks_only(self):
        self.assertTrue(hasattr(RoleHookAPI, "on_after_parse"))
        self.assertFalse(hasattr(RoleHookAPI, "register_edge_middleware"))
        self.assertFalse(hasattr(RoleHookAPI, "on_event_received"))


class LoaderRoutingTest(unittest.TestCase):
    def _write(self, directory: Path, name: str, kind: str) -> Path:
        path = directory / f"{name}.py"
        path.write_text(
            f"PLUGIN_KIND = {kind!r}\n"
            "def setup(api):\n"
            "    global captured\n"
            "    captured = type(api).__name__\n",
            encoding="utf-8",
        )
        return path

    def test_routes_by_kind(self):
        with tempfile.TemporaryDirectory() as d:
            directory = Path(d)
            called = []

            def factory(tag):
                def make():
                    called.append(tag)
                    return object()
                return make

            for name, kind in (("s", "surface"), ("r", "role"), ("i", "interface")):
                self._write(directory, name, kind)
            loader = PluginLoader(
                api_factory=factory("surface"),
                role_api_factory=factory("role"),
                interface_api_factory=factory("interface"),
            )
            count = loader.load_directory(directory)
            self.assertEqual(count, 3)
            self.assertEqual(sorted(called), ["interface", "role", "surface"])


class OwnershipTest(unittest.IsolatedAsyncioTestCase):
    async def test_runtime_owns_surface_and_role_domain_owns_hooks(self):
        from scenarios.harness import build

        with tempfile.TemporaryDirectory() as d:
            h = await build(save_dir=d)
            self.assertIs(h.pipeline.runtime.roles, h.roles)
            self.assertIs(h.pipeline.runtime.plugins.runtime, h.pipeline.runtime)
            self.assertIs(
                h.pipeline.runtime.plugins.activation_gate,
                h.pipeline.runtime.activation_gate,
            )
            self.assertIs(
                h.pipeline.runtime.roles.global_hooks, h.roles.global_hooks
            )

    async def test_surface_roles_are_read_only_projections(self):
        from scenarios.harness import build

        with tempfile.TemporaryDirectory() as d:
            h = await build(save_dir=d)
            view = h.pipeline.make_api().views.roles.get("elder")
            self.assertIsNotNone(view)
            self.assertTrue(hasattr(view, "view"))
            self.assertTrue(hasattr(view, "profile"))
            for mutator in ("remember", "forget", "save", "set_mood", "apply_effect"):
                self.assertFalse(hasattr(view, mutator), mutator)

    async def test_plugin_context_reads_all_domains_but_writes_are_projected(self):
        from scenarios.harness import build

        with tempfile.TemporaryDirectory() as d:
            h = await build(save_dir=d)
            views = h.pipeline.make_api().views
            role = views.roles.get("elder")
            role_runtime = views.runtimes.get("elder")
            self.assertIsNotNone(role)
            self.assertIsNotNone(role_runtime)
            self.assertIsNotNone(views.topology)
            self.assertIsNotNone(views.scheduler)
            for mutator in ("remember", "supersede", "apply_effect"):
                self.assertFalse(hasattr(role, mutator), mutator)
                self.assertFalse(hasattr(role_runtime, mutator), mutator)

    async def test_plugin_can_add_and_remove_edge(self):
        from scenarios.harness import build

        with tempfile.TemporaryDirectory() as d:
            h = await build(save_dir=d)
            api = h.pipeline.make_api()
            api.add_edge("elder", "blacksmith")
            self.assertIsNotNone(
                h.pipeline.runtime.topology.edge("elder", "blacksmith")
            )
            api.remove_edge("elder", "blacksmith")
            self.assertIsNone(
                h.pipeline.runtime.topology.edge("elder", "blacksmith")
            )
            api.close()


class RegistrationLedgerTest(unittest.TestCase):
    def test_close_revokes_registrations(self):
        from npc_agent.conversation.graph import SpeechMessage
        from npc_agent.conversation.plugins.api import PluginAPI, ToolRegistry
        from npc_agent.conversation.role.effect_registry import default_effect_registry
        from npc_agent.shared.events import EventStream
        from npc_agent.shared.tool_contracts import ToolResult

        routes: list = []
        deliveries: dict = {}
        handles: list = []

        def add_route(middleware, **_kwargs):
            routes.append(middleware)

            def undo():
                routes.remove(middleware)

            handles.append(undo)
            return undo

        def add_delivery(message_type, handler):
            deliveries[message_type] = handler

            def undo():
                deliveries.pop(message_type, None)

            handles.append(undo)
            return undo

        tools = ToolRegistry()
        effects = default_effect_registry()
        api = PluginAPI(
            events=EventStream(),
            tools=tools,
            effect_registry=effects,
            register_route_middleware=add_route,
            register_delivery_handler=add_delivery,
        )

        async def tool(call, role_id):
            return ToolResult(call.call_id, True, {})

        api.register_tool("t", tool)
        api.register_route_middleware(lambda edge, msg: msg)
        api.register_effect("poisoned", lambda role, eff: (True, ""), "中毒")
        api.register_delivery_handler(SpeechMessage, lambda role_runtime, msg, g: None)

        self.assertIn("t", tools._tools)
        self.assertIn("poisoned", effects.kinds())
        self.assertEqual(len(routes), 1)
        self.assertIn(SpeechMessage, deliveries)

        api.close()
        self.assertNotIn("t", tools._tools)
        self.assertNotIn("poisoned", effects.kinds())
        self.assertEqual(routes, [])
        self.assertNotIn(SpeechMessage, deliveries)


if __name__ == "__main__":
    unittest.main()