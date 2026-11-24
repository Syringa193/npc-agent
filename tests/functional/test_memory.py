"""默认记忆：观察同步、检索与状态渲染（不调用 LLM）。"""

import unittest

from conversation.role.hooks.defaults.memory import (
    MemoryContributor,
    MemoryRecord,
    MemoryStore,
    RoleStateContributor,
)
from conversation.role.hooks.defaults.memory.memory_retrieval import (
    query_text,
    summarize_records,
)
from conversation.role.hooks.defaults.memory.memory_sync import (
    history_record,
)
from conversation.types import HistoryEntry


class _FakeRole:
    """MemoryContributor 需要的最小角色表面。"""

    def __init__(self, role_id: str, history: list[HistoryEntry]) -> None:
        """保存 id 与历史。"""
        self.id = role_id
        self.history = history


class MemorySyncTest(unittest.TestCase):
    """历史条目 -> 记忆记录。"""

    def test_observation_becomes_perception(self):
        """观察条目记为 perception，来源取自 meta。"""
        record = history_record(
            "x",
            0,
            HistoryEntry(
                "observation",
                {"text": "磨坊起火"},
                source_id="world",
            ),
            {},
        )
        self.assertEqual(record.kind, "perception")
        self.assertIn("磨坊起火", record.text)

    def test_dialogue_entry(self):
        """对话条目记为 dialogue，玩家/角色区分。"""
        record = history_record(
            "x",
            1,
            HistoryEntry("dialogue", {"text": "你好"}, source_id="player"),
            {},
        )
        self.assertEqual(record.kind, "dialogue")
        self.assertIn("玩家", record.text)


class MemoryContributionTest(unittest.TestCase):
    """检索注入与状态渲染。"""

    def test_contributor_renders_retrieved_memory(self):
        """有非秘密记忆时渲染 [你记得]。"""
        store = MemoryStore()
        store.add(
            MemoryRecord(
                id="x:1",
                role_id="x",
                kind="perception",
                text="磨坊起火",
                importance=5,
            )
        )
        contributor = MemoryContributor(store)
        role = _FakeRole("x", [])
        messages = contributor.render(role, "reply", {"text": "磨坊怎么了？"}, {})
        text = "\n".join(m.content for m in messages)
        self.assertIn("[你记得]", text)
        self.assertIn("磨坊起火", text)

    def test_role_state_contributor_renders_relationships(self):
        """角色状态 contributor 渲染场景与关系。"""
        contributor = RoleStateContributor()
        role = _FakeRole("x", [])
        messages = contributor.render(
            role,
            "reply",
            {},
            {
                "_memory": {
                    "time": "夜晚",
                    "location": "磨坊",
                    "relationships": {"player": {"trust": 0.8}},
                    "mood": {"emotion": "紧张"},
                }
            },
        )
        text = "\n".join(m.content for m in messages)
        self.assertIn("地点：磨坊", text)
        self.assertIn("对player", text)

    def test_summarize_creates_pinned_record(self):
        """摘要器生成 pinned summary。"""
        store = MemoryStore()
        for index in range(3):
            store.add(
                MemoryRecord(
                    id=f"x:{index}",
                    role_id="x",
                    kind="perception",
                    text=f"事件{index}",
                    importance=5,
                )
            )
        summary = summarize_records(store, "x", summary_id="s1")
        self.assertIsNotNone(summary)
        self.assertTrue(summary.pinned)
        self.assertIn("事件0", summary.text)

    def test_query_text_passthrough(self):
        """检索查询直接使用触发文本。"""
        self.assertEqual(query_text("磨坊怎么了"), "磨坊怎么了")
