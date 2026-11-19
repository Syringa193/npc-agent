"""效果注册表：核心默认空，新增效果类型由插件注册，不修改核心 if/elif。"""

import unittest

from npc_agent.conversation.role import Role, RoleCard, RoleProfile
from npc_agent.shared.internal_effect import InternalEffect
from npc_agent.shared.llm_messages import Message
from npc_agent.shared.response import ResponseParseError, parse_response, schema_hint


def _role() -> Role:
    return Role(RoleProfile(RoleCard("x", "测试", "设定")))


def _poison(target, effect):
    target.history.append(Message("system", "poisoned"))
    return True, ""


class EffectRegistryTest(unittest.TestCase):
    def test_default_registry_is_empty(self):
        self.assertEqual(_role().effect_kinds, ())

    def test_new_kind_can_be_registered_and_applied(self):
        role = _role()
        role.effects.register("poisoned", _poison, "中毒")
        self.assertIn("poisoned", role.effect_kinds)
        ok, reason = role.apply_effect(
            InternalEffect(
                source_id="elder", target_id=role.id, kind="poisoned"
            )
        )
        self.assertTrue(ok, reason)
        self.assertEqual(role.history[-1].content, "poisoned")

    def test_parser_and_schema_follow_registered_kinds(self):
        kinds = ("remember", "poisoned")
        response = parse_response(
            '{"say": null, "actions": [], "effects": '
            '[{"kind": "poisoned", "target": "x", "reason": "毒药"}]}',
            kinds,
        )
        self.assertEqual(response.effects[0].kind, "poisoned")
        hint = schema_hint(kinds)
        self.assertIn("poisoned", hint)
        self.assertNotIn("relationship", hint)

    def test_parser_rejects_unregistered_kind(self):
        with self.assertRaises(ResponseParseError):
            parse_response(
                '{"say": null, "actions": [], "effects": '
                '[{"kind": "poisoned", "target": "x"}]}',
                ("remember",),
            )

    def test_effect_open_params_reach_handler(self):
        role = _role()
        seen = {}

        def poison(target, effect):
            seen.update(effect.data)
            target.history.append(Message("system", "poisoned"))
            return True, ""

        role.effects.register("poisoned", poison, "中毒")
        response = parse_response(
            '{"say": null, "actions": [], "effects": '
            '[{"kind": "poisoned", "target": "x", "duration": 3, "stacks": 2}]}',
            ("poisoned",),
        )
        effect = response.effects[0]
        self.assertEqual(effect.data["duration"], 3)
        self.assertEqual(effect.data["stacks"], 2)
        ok, reason = role.apply_effect(effect)
        self.assertTrue(ok, reason)
        self.assertEqual(seen["duration"], 3)

    def test_explicit_data_field_merges(self):
        response = parse_response(
            '{"say": null, "actions": [], "effects": '
            '[{"kind": "remember", "target": "x", "data": {"a": 1}, "b": 2}]}',
            ("remember",),
        )
        self.assertEqual(response.effects[0].data, {"a": 1, "b": 2})


if __name__ == "__main__":
    unittest.main()