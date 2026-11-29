"""灰港组合存档：游戏状态 + 角色历史/卡补丁 + MemoryStore 往返。"""

import json
import tempfile
import unittest
from pathlib import Path

from conversation.role.store.record_store import JsonRecordStore
from conversation.types import Effect
from tests.scenarios.greyhaven_chain import (
    GreyhavenPolicyProvider,
    build_greyhaven,
)
from tests.scenarios.greyhaven_save import SAVE_VERSION, load_combined, save_combined


class GreyhavenCombinedSaveTest(unittest.IsolatedAsyncioTestCase):
    """灰港组合存档加载后的状态一致性。"""

    async def test_game_history_memory_and_card_update_restore(self):
        """游戏状态、历史、记忆与卡补丁都能恢复。"""
        with tempfile.TemporaryDirectory() as save_dir:
            h = await build_greyhaven(GreyhavenPolicyProvider(), save_dir)
            await h.director.beacon_out()
            await h.director.player_talk("eileen", "你看见谁上塔了吗？")
            await h.director.mill_fire(save_lea=True)
            await h.director.next_day()
            await h.director.act2_council("mara")
            await h.director.act2_eileen_talk(promise=True)
            await h.director.act2_night_transfer()
            await h.pipeline.deliver_effect(
                Effect(
                    "test",
                    "eileen",
                    "update_card",
                    reason="test",
                    data={"goals": ["成为临时守灯人"]},
                )
            )
            save_path = Path(save_dir) / "combined.json"
            save_combined(h, save_path)

            restored_provider = GreyhavenPolicyProvider()
            with tempfile.TemporaryDirectory() as restored_dir:
                loaded = await load_combined(
                    save_path, restored_dir, restored_provider
                )
                state = loaded.game.get_world_state()
                eileen = loaded.pipeline.get_role_view("eileen")
                history = loaded.pipeline.get_role_history("eileen")
                self.assertEqual(state["time"], "第三天")
                self.assertTrue(state["flags"]["lea_alive"])
                self.assertIn(
                    "你看见谁上塔了吗？",
                    "\n".join(
                        json.dumps(entry.payload, ensure_ascii=False, sort_keys=True)
                        for entry in history
                    ),
                )
                self.assertTrue(loaded.stack.memory.for_role("eileen"))
                self.assertEqual(eileen.card.goals, ("成为临时守灯人",))
                observation = next(
                    entry
                    for entry in history
                    if entry.payload.get("text") == "你看见谁上塔了吗？"
                )
                self.assertEqual(observation.kind, "observation")
                self.assertEqual(observation.source_id, "player")

    async def test_load_rejects_old_version_and_clears_target_records(self):
        """旧版存档被拒绝，恢复前清空目标记录目录。"""
        with tempfile.TemporaryDirectory() as save_dir:
            harness = await build_greyhaven(GreyhavenPolicyProvider(), save_dir)
            save_path = Path(save_dir) / "combined.json"
            save_combined(harness, save_path)
            data = json.loads(save_path.read_text(encoding="utf-8"))
            data["version"] = 1
            save_path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(ValueError):
                await load_combined(
                    save_path,
                    Path(save_dir) / "restored",
                    GreyhavenPolicyProvider(),
                )

            data["version"] = SAVE_VERSION
            save_path.write_text(json.dumps(data), encoding="utf-8")
            restored_dir = Path(save_dir) / "restored"
            restored_dir.mkdir()
            target = JsonRecordStore(restored_dir / "records.jsonl")
            target.append("old", {"role_id": "eileen"})
            await load_combined(
                save_path,
                restored_dir,
                GreyhavenPolicyProvider(),
            )
            self.assertNotIn("old", [record.kind for record in target.read()])

    async def test_dead_role_is_closed_after_restore(self):
        """存档中已死亡的角色在恢复后不会重新打开。"""
        with tempfile.TemporaryDirectory() as save_dir:
            h = await build_greyhaven(GreyhavenPolicyProvider(), save_dir)
            await h.director.mill_fire(save_lea=False)
            save_path = Path(save_dir) / "combined.json"
            save_combined(h, save_path)

            restored_provider = GreyhavenPolicyProvider()
            with tempfile.TemporaryDirectory() as restored_dir:
                loaded = await load_combined(
                    save_path, restored_dir, restored_provider
                )
                state = loaded.game.get_world_state()
                self.assertIn("lea", state["dead"])
                self.assertIsNone(loaded.pipeline.get_role_view("lea"))


if __name__ == "__main__":
    unittest.main()
