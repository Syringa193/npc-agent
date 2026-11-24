"""角色存档基础设施：安全键、生命周期与版本边界。"""

import tempfile
import unittest
from pathlib import Path

from conversation.role.store import (
    JsonRoleStore,
    StoreKeyError,
    atomic_write_json,
)
from conversation.types import HistoryEntry


class JsonRoleStoreTest(unittest.TestCase):
    """JSON 角色存档的安全与版本边界。"""

    def test_rejects_unsafe_role_ids(self):
        """拒绝路径穿越形式的安全键。"""
        with tempfile.TemporaryDirectory() as directory:
            store = JsonRoleStore(Path(directory))
            with self.assertRaises(StoreKeyError):
                store.save("../escape", [])
            with self.assertRaises(StoreKeyError):
                store.load("a/b")

    def test_delete_and_list_ids(self):
        """删除与列举角色存档。"""
        with tempfile.TemporaryDirectory() as directory:
            store = JsonRoleStore(Path(directory))
            store.save("b", [HistoryEntry("observation", {"text": "b"})])
            store.save("a", [HistoryEntry("observation", {"text": "a"})])

            self.assertEqual(store.list_ids(), ("a", "b"))
            self.assertTrue(store.delete("a"))
            self.assertEqual(store.list_ids(), ("b",))
            self.assertFalse(store.delete("a"))

    def test_newer_record_version_is_rejected(self):
        """拒绝未来版本的存档记录。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "future.json"
            atomic_write_json(
                path,
                {"version": 999, "history": []},
            )
            store = JsonRoleStore(Path(directory))
            with self.assertRaises(ValueError):
                store.load("future")

    def test_roundtrip_keeps_history_shape(self):
        """存档往返保留历史类型、开放载荷与来源。"""
        with tempfile.TemporaryDirectory() as directory:
            store = JsonRoleStore(Path(directory))
            store.save(
                "x",
                [
                    HistoryEntry("observation", {"text": "问"}, source_id="player"),
                    HistoryEntry("dialogue", {"say": "答"}, source_id="x"),
                ],
            )
            record = store.load("x")
            self.assertEqual(
                [(entry.kind, entry.payload) for entry in record.history],
                [("observation", {"text": "问"}), ("dialogue", {"say": "答"})],
            )
            self.assertEqual(record.history[0].source_id, "player")


if __name__ == "__main__":
    unittest.main()
