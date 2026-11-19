"""上下文组装：稳定性分层、触发尾部、窗口与裁剪、来源过滤。"""

import unittest

from npc_agent.conversation.role.context.builder import ContextBuilder
from npc_agent.conversation.role.context.contributors import DialogueHistory, default_contributors
from npc_agent.conversation.role import ContextPolicy, Role, RoleCard, RoleProfile
from npc_agent.shared.intent import TurnIntent


def _role(**ctx):
    card = RoleCard("x", "测试", "设定", secrets=["秘密"])
    return Role(RoleProfile(card, context=ContextPolicy(**ctx)))


class ContextBuilderTest(unittest.TestCase):
    def _builder(self):
        b = ContextBuilder()
        for c in default_contributors("世界观"):
            b.register(c)
        return b

    def test_static_first_trigger_last(self):
        role = _role()
        build = self._builder().build(role, TurnIntent.reply("x", "你好"), {})
        self.assertEqual(build.messages[0].role, "system")
        self.assertEqual(build.messages[-1].role, "user")
        self.assertEqual(build.messages[-1].content, "你好")

    def test_react_trigger_is_system_tail(self):
        from npc_agent.shared.inputs import EventKind, PerceivedEvent

        role = _role()
        event = PerceivedEvent("x", EventKind.WORLD_CHANGE, "有贼", "world")
        build = self._builder().build(role, TurnIntent.react(event), {})
        self.assertEqual(build.messages[-1].role, "system")
        self.assertIn("有贼", build.messages[-1].content)

    def test_history_window(self):
        role = _role(history_window=2)
        role.append_exchange("问一", "答一")
        role.append_exchange("问二", "答二")
        msgs = DialogueHistory().render(role, TurnIntent.reply("x", "问三"), {})
        self.assertEqual([m.content for m in msgs], ["问二", "答二"])

    def test_allowed_sources_filter(self):
        role = _role(allowed_sources=["system_instructions", "history"])
        build = self._builder().build(role, TurnIntent.reply("x", "你好"), {})
        sources = {b.source for b in build.blocks}
        self.assertTrue(sources <= {"system_instructions", "history"})

    def test_max_prompt_chars_trims_volatile(self):
        role = _role(max_prompt_chars=200)
        role.append_exchange("问", "答" * 100)
        build = self._builder().build(role, TurnIntent.reply("x", "你好"), {})
        self.assertGreaterEqual(len(build.blocks), 1)
        self.assertEqual(build.messages[-1].content, "你好")  # 触发永远保留


if __name__ == "__main__":
    unittest.main()