"""定向发言参考插件：route middleware 受众过滤（核心不内置 audience）。"""

import tempfile
import unittest
from types import SimpleNamespace

from npc_agent.conversation.graph.messages import SpeechMessage
from npc_agent.conversation.plugins.reference.audience import AudiencePlugin
from npc_agent.conversation.role import RoleCard, RoleProfile
from npc_agent.inbound import direct_event
from npc_agent.shared.turn import TurnStarted, WavefrontPropagated
from scenarios.harness import build


class AudienceRouteTest(unittest.TestCase):
    def test_directed_filters_non_targets_and_hides_source(self):
        plugin = AudiencePlugin()
        plugin.direct("t1", ["a"])
        msg = SpeechMessage(source_id="elder", text="悄悄话", turn_id="t1")
        kept = plugin._route(SimpleNamespace(target_id="a"), msg)
        self.assertIsNotNone(kept)
        self.assertFalse(kept.visible)
        dropped = plugin._route(SimpleNamespace(target_id="b"), msg)
        self.assertIsNone(dropped)

    def test_unmarked_turn_propagates_publicly(self):
        plugin = AudiencePlugin()
        msg = SpeechMessage(source_id="elder", text="公开", turn_id="t2")
        kept = plugin._route(SimpleNamespace(target_id="anyone"), msg)
        self.assertIs(kept, msg)
        self.assertTrue(kept.visible)


class AudienceIntegrationTest(unittest.IsolatedAsyncioTestCase):
    async def test_whisper_reaches_only_target(self):
        with tempfile.TemporaryDirectory() as d:
            def edit(ch):
                ch.add("elder", "blacksmith", can_activate=True)
                ch.add("elder", "bystander", can_activate=True)

            h = await build(save_dir=d, graph_edit=edit)
            await h.pipeline.open_role(
                RoleProfile(RoleCard("bystander", "旁观者", "设定"))
            )

            audience = AudiencePlugin()
            audience.install(h.pipeline.make_api())

            def mark(event: TurnStarted) -> None:
                if event.role_id == "elder" and event.turn_id:
                    audience.direct(event.turn_id, ["blacksmith"])

            h.events.on_event(TurnStarted, mark)
            targets: list[str] = []
            h.events.on_event(
                WavefrontPropagated, lambda e: targets.append(e.target_id)
            )

            await h.pipeline.submit(direct_event("elder", "只告诉铁匠"))
            self.assertIn("blacksmith", targets)
            self.assertNotIn("bystander", targets)


if __name__ == "__main__":
    unittest.main()