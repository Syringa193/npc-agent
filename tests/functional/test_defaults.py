"""默认栈预设：组件列表与最小预设。"""

import tempfile
import unittest
from pathlib import Path

from tests.support.harness import build as build_scenario
from conversation.role import RoleProfile
from conversation.role.context.builder import ContextBuilder
from conversation.role.context.contributors import (
    default_contributors,
)
from conversation.role.store import JsonRoleStore
from pipeline import Pipeline, install_preset
from tests.support.roles import make_card


class _Game:
    """最小游戏端口替身。"""

    def get_world_state(self):
        """返回空世界状态。"""
        return {}

    def get_role_view(self, role_id):
        """返回空角色视图。"""
        return {}

    def apply_state_update(self, updates):
        """忽略廉价状态更新。"""
        return None

    async def dispatch(self, role_id, response, turn_id=""):
        """不交付任何动作。"""
        return []


class DefaultsTest(unittest.IsolatedAsyncioTestCase):
    """预设档位与逐项开关。"""

    async def test_standard_components(self):
        """standard：actions/card_updates/intake/propagation/audience/memory。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(None, save_dir=directory)
            self.assertEqual(
                h.stack.components,
                (
                    "actions",
                    "card_updates",
                    "intake",
                    "propagation",
                    "audience",
                    "memory",
                ),
            )

    async def test_full_requires_explicit_permissions(self):
        """full 不再从活角色隐式推导权限。"""
        with tempfile.TemporaryDirectory() as directory:
            builder = ContextBuilder()
            for contributor in default_contributors("世界"):
                builder.register(contributor)
            game = _Game()
            pipeline = Pipeline(
                llm_provider=None,
                context_builder=builder,
                role_store=JsonRoleStore(Path(directory)),
                game_input=game,
                game_output=game,
            )
            from pipeline import install_preset

            with self.assertRaises(ValueError):
                install_preset(pipeline, preset="full")
            stack = install_preset(
                pipeline,
                preset="minimal",
                ordering=True,
                priority=True,
            )
            self.assertEqual(
                stack.components, ("ordering", "priority")
            )
            stack.close()

    async def test_minimal_has_no_plugins(self):
        """minimal：只有核心机制，无默认插件。"""
        with tempfile.TemporaryDirectory() as directory:
            builder = ContextBuilder()
            for contributor in default_contributors("世界"):
                builder.register(contributor)
            game = _Game()
            pipeline = Pipeline(
                llm_provider=None,
                context_builder=builder,
                role_store=JsonRoleStore(Path(directory)),
                game_input=game,
                game_output=game,
            )
            stack = install_preset(pipeline, preset="minimal")
            self.assertEqual(stack.components, ())
            await pipeline.open_role(RoleProfile.from_card(make_card("x")))
            capabilities = pipeline.snapshot()["plugins"]
            self.assertEqual(capabilities["activation_policies"], 0)
            self.assertEqual(capabilities["route_middlewares"], 0)
            self.assertEqual(capabilities["declarable_effects"], [])
            stack.close()
