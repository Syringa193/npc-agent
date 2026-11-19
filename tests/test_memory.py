"""角色历史与存档：纯数据往返、提交写历史、窗口裁剪。

记忆/信念/摘要等不内置（由 hooks/contributor 扩展），这里只验证核心持久域。
"""

import tempfile
import unittest
from pathlib import Path

from npc_agent.conversation.role import Role, RoleCard, RoleProfile
from npc_agent.conversation.role.manager import RoleManager
from npc_agent.conversation.role.store import JsonRoleStore
from npc_agent.shared.intent import TurnIntent
from npc_agent.shared.llm_messages import Message
from npc_agent.shared.response import RoleResponse
from npc_agent.shared.start_mode import StartMode


class StoreTest(unittest.TestCase):
    def test_store_pure_data_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            store = JsonRoleStore(Path(d))
            store.save("x", [Message("user", "问"), Message("assistant", "答")], "off")
            record = store.load("x")
            self.assertEqual([m.content for m in record.history], ["问", "答"])
            self.assertEqual(record.start_mode, "off")

    def test_role_manager_restores(self):
        with tempfile.TemporaryDirectory() as d:
            roles = RoleManager(JsonRoleStore(Path(d)))
            card = RoleCard("x", "测试", "设定")
            role = roles.open(RoleProfile(card))
            role.append_exchange("问", "答")
            role.set_start_mode(StartMode.OFF)
            roles.save(role)
            roles.close("x")
            roles2 = RoleManager(JsonRoleStore(Path(d)))
            restored = roles2.open(RoleProfile(card))
            self.assertEqual(restored.turn_count, 1)
            self.assertIs(restored.start_mode, StartMode.OFF)


class RoleHistoryTest(unittest.TestCase):
    def test_reply_keeps_user_silent_no_assistant(self):
        role = Role(RoleProfile(RoleCard("x", "测试", "设定")))
        role.commit_turn(TurnIntent.reply("x", "你好"), RoleResponse(say=None, actions=[]))
        self.assertEqual([m.role for m in role.history], ["user"])
        role.commit_turn(TurnIntent.reply("x", "在吗"), RoleResponse(say="在", actions=[]))
        self.assertEqual([m.role for m in role.history], ["user", "user", "assistant"])

    def test_trim_history(self):
        role = Role(RoleProfile(RoleCard("x", "测试", "设定")))
        for i in range(10):
            role.append_exchange(f"问{i}", f"答{i}")
        trimmed = role.trim_history(4)
        self.assertEqual(trimmed, 16)
        self.assertEqual(len(role.history), 4)


if __name__ == "__main__":
    unittest.main()