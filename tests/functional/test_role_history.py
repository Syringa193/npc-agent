"""角色历史：中立观察、开放载荷、回合计数与存档往返。"""

import tempfile
import unittest
from pathlib import Path

from conversation.role import Role, RoleCard, RoleProfile
from conversation.role.store import JsonRoleStore
from tests.support.harness import build as build_scenario
from conversation.types import HistoryEntry, RoleResponse


class RoleHistoryTest(unittest.IsolatedAsyncioTestCase):
    """历史条目类型与持久化。"""

    def _role(self) -> Role:
        """构造一个最小角色。"""
        return Role(RoleProfile(RoleCard("x", "测试", "设定")))

    def test_observation_then_commit(self):
        """观察保存开放载荷；提交只追加台词；回合数只数发言。"""
        role = self._role()
        role.record_observation(
            HistoryEntry(
                "observation",
                {"text": "你好", "salience": 0.9, "custom": {"x": 1}},
                source_id="player",
            )
        )
        role.commit_turn("reply", RoleResponse("回答", []))
        history = role.history_snapshot()
        self.assertEqual(
            [entry.kind for entry in history],
            ["observation", "dialogue"],
        )
        self.assertEqual(history[0].source_id, "player")
        self.assertEqual(history[0].payload["custom"], {"x": 1})
        self.assertEqual(history[1].payload, {"say": "回答"})
        self.assertEqual(role.turn_count, 1)

    async def test_runtime_preserves_payload_without_text_or_kind(self):
        """没有 text/kind 的任意 key-value 信号也能原样进入历史。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(save_dir=directory)
            payload = {
                "gesture": "wave",
                "amplitude": 0.7,
                "custom": {"visible_to": ["blacksmith"]},
            }
            result = await h.pipeline.perceive_role(
                "blacksmith",
                payload,
                source_id="player",
                can_activate=False,
            )
            self.assertIsNone(result)
            entry = h.pipeline.get_role_history("blacksmith")[0]
            self.assertEqual(entry.payload, payload)
            self.assertEqual(entry.kind, "observation")

    def test_silent_commit_adds_nothing(self):
        """沉默不写空台词，回合数不涨。"""
        role = self._role()
        role.commit_turn("react", RoleResponse(None, []))
        self.assertEqual(role.history_snapshot(), ())
        self.assertEqual(role.turn_count, 0)

    async def test_rejected_observation_is_persisted(self):
        """gate 拒绝的观察仍立即写入角色存档。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(
                save_dir=directory,
                intake_overrides={
                    "blacksmith": {"threshold": 0.9, "cooldown_seconds": 0}
                },
            )
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "低声细语", "salience": 0.1},
                source_id="world",
            )
            self.assertIsNone(result)
            saved = h.pipeline.get_saved_role("blacksmith")
            self.assertEqual(
                [(entry.kind, entry.payload) for entry in saved.history],
                [("observation", {"text": "低声细语", "salience": 0.1})],
            )

    def test_store_roundtrip_preserves_payload_and_source(self):
        """存档往返保留观察类型、开放载荷与来源。"""
        role = self._role()
        role.record_observation(
            HistoryEntry(
                "observation",
                {"kind": "heard_speech", "text": "远处有人喊", "distance": 12},
                source_id="y",
                meta={"zone": "square"},
            )
        )
        role.commit_turn("reply", RoleResponse("听见了", []))
        with tempfile.TemporaryDirectory() as directory:
            store = JsonRoleStore(Path(directory))
            store.save("x", list(role.history_snapshot()))
            loaded = store.load("x")
        self.assertEqual(
            [entry.kind for entry in loaded.history],
            ["observation", "dialogue"],
        )
        self.assertEqual(loaded.history[0].payload["distance"], 12)
        self.assertEqual(loaded.history[0].source_id, "y")
        self.assertEqual(loaded.history[0].meta, {"zone": "square"})

    def test_snapshot_is_immutable_copy(self):
        """history_snapshot 不暴露可变容器。"""
        role = self._role()
        role.append_entry(HistoryEntry("observation", {"text": "一"}))
        snapshot = role.history_snapshot()
        role.append_entry(HistoryEntry("observation", {"text": "二"}))
        self.assertEqual(len(snapshot), 1)
