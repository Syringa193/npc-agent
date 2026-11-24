"""正交权限插件：边权限与模型效果写权限分别生效。"""

import tempfile
import unittest

from conversation.plugins.defaults.edge_permissions import parse_permission
from conversation.plugins.defaults.effect_guard import EffectGuardPlugin
from conversation.types import Effect, EffectResult
from tests.support.harness import build as build_scenario


class PermissionTest(unittest.IsolatedAsyncioTestCase):
    """模型声明 effect 的来源写权限与每回合配额。"""

    async def test_effect_guard_checks_kind_quota_and_trusted_effects(self):
        """拒绝未授权 kind 与超配额效果；可信 effect 不经模型配额。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(save_dir=directory)
            api = h.pipeline.make_api()
            permissions = {
                ("elder", "blacksmith"): parse_permission(
                    {"writes": ["ping"], "max_effects": 1}
                )
            }
            EffectGuardPlugin(permissions=permissions).install(api)
            handled = []

            def handler(node, effect):
                """记录效果并接受。"""
                handled.append(effect)
                return EffectResult(False, "handled")

            api.register_effect("ping", handler, declarable=True)
            api.register_effect("boom", handler, declarable=True)

            first = await h.pipeline.deliver_effect(
                Effect(
                    "elder",
                    "blacksmith",
                    "ping",
                    meta={"origin_turn_id": "elder:1"},
                )
            )
            second = await h.pipeline.deliver_effect(
                Effect(
                    "elder",
                    "blacksmith",
                    "ping",
                    meta={"origin_turn_id": "elder:1"},
                )
            )
            denied_kind = await h.pipeline.deliver_effect(
                Effect(
                    "elder",
                    "blacksmith",
                    "boom",
                    meta={"origin_turn_id": "elder:1"},
                )
            )
            trusted = await h.pipeline.deliver_effect(
                Effect("game", "blacksmith", "ping")
            )

            self.assertTrue(first.accepted)
            self.assertFalse(second.accepted)
            self.assertEqual(second.reason, "too_many_effects")
            self.assertFalse(denied_kind.accepted)
            self.assertEqual(denied_kind.reason, "effect_not_allowed")
            self.assertTrue(trusted.accepted)
            self.assertEqual(len(handled), 2)
