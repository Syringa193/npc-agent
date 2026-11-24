"""灰港 Act 1 完整链路：游戏事件 → 感知 → 记忆 → 策略 → 动作 → 世界状态。"""

import tempfile
import unittest

from inbound import EngineEvent
from tests.scenarios.greyhaven_chain import (
    GreyhavenPolicyProvider,
    build_greyhaven,
)


class GreyhavenChainTest(unittest.IsolatedAsyncioTestCase):
    """灰港完整游戏链路的分支验收。"""

    async def _through_trial(self, h, *, save_lea: bool = True):
        """推进到第三天审判，供多个分支用例复用。"""
        await h.director.beacon_out()
        await h.director.player_talk("eileen", "你看见谁上塔了吗？")
        await h.director.mill_fire(save_lea=save_lea)
        await h.director.next_day()
        await h.director.act2_council("mara")
        await h.director.act2_eileen_talk(promise=True)
        await h.director.act2_garen_talk()
        await h.director.act2_vera_talk(immunity=True)
        await h.director.act2_silas_offer(accept=False)
        await h.director.act2_roy_leak(detain=True)
        await h.director.act2_night_transfer()
        return await h.director.act3_trial("expose")

    async def test_offscreen_fire_drives_garen_action(self):
        """离屏火灾驱动格伦移动，且不污染艾琳记忆。"""
        with tempfile.TemporaryDirectory() as save_dir:
            h = await build_greyhaven(GreyhavenPolicyProvider(), save_dir)
            await h.director.mill_fire(save_lea=True)
            state = h.game.get_world_state()

        self.assertEqual(state["role_locations"]["garen"], "mill")
        self.assertTrue(state["flags"]["lea_alive"])
        self.assertTrue(
            any("磨坊起火" in event["text"] for event in state["events"]["garen"])
        )
        self.assertFalse(
            any("莉亚被困" in event["text"] for event in state["events"]["eileen"])
        )

    async def test_beacon_out_moves_eileen_to_tower(self):
        """守夜灯事件驱动艾琳前往塔楼。"""
        with tempfile.TemporaryDirectory() as save_dir:
            h = await build_greyhaven(GreyhavenPolicyProvider(), save_dir)
            await h.director.beacon_out()
            state = h.game.get_world_state()

        self.assertEqual(state["role_locations"]["eileen"], "tower")

    async def test_next_day_garen_recalls_and_player_moves(self):
        """次日格伦能回忆火灾，玩家移动到对话地点。"""
        with tempfile.TemporaryDirectory() as save_dir:
            h = await build_greyhaven(GreyhavenPolicyProvider(), save_dir)
            await h.director.mill_fire(save_lea=True)
            await h.director.next_day()
            result = await h.director.player_talk(
                "garen", "昨晚磨坊那边怎么样？"
            )
            state = h.game.get_world_state()

        self.assertIsNotNone(result)
        self.assertEqual(result.response.say, "我记得磨坊那晚。")
        self.assertEqual(state["player_location"], "mill")

    async def test_engine_adapter_resolves_location_and_all(self):
        """引擎适配器能展开地点与全镇受众。"""
        with tempfile.TemporaryDirectory() as save_dir:
            h = await build_greyhaven(GreyhavenPolicyProvider(), save_dir)
            h.game.state["role_locations"]["eileen"] = "square"
            h.game.state["role_locations"]["garen"] = "square"
            adapter = h.director.adapter

            local = adapter.adapt(
                EngineEvent(
                    source_id="player",
                    audience="location:square",
                    payload={
                        "kind": "heard_speech",
                        "text": "广场上的人听见了。",
                        "salience": 0.8,
                    },
                )
            )
            everyone = adapter.adapt(
                EngineEvent(
                    source_id="world",
                    audience="all",
                    payload={
                        "kind": "world_change",
                        "text": "全镇都听见了。",
                        "salience": 1.0,
                    },
                )
            )

        self.assertEqual({item.role_id for item in local}, {"eileen", "garen"})
        self.assertIn("eileen", {item.role_id for item in everyone})
        self.assertIn("silas", {item.role_id for item in everyone})

    async def test_public_speech_only_reaches_present_roles(self):
        """公开讲话只触达同地点角色。"""
        with tempfile.TemporaryDirectory() as save_dir:
            h = await build_greyhaven(GreyhavenPolicyProvider(), save_dir)
            h.game.move_player("square")
            h.game.state["role_locations"]["eileen"] = "square"
            h.game.state["role_locations"]["garen"] = "square"
            results = await h.director.public_speech("镇长宣布宵禁。")
            state = h.game.get_world_state()

        self.assertEqual(len(results), 2)  # Eileen + Garen
        self.assertIn("镇长宣布宵禁", state["events"]["eileen"][0]["text"])
        self.assertFalse(state["events"]["thomas"])
        self.assertFalse(state["events"]["vera"])

    async def test_full_five_act_path_saves_town(self):
        """完整五幕主路径可保住镇子。"""
        with tempfile.TemporaryDirectory() as save_dir:
            h = await build_greyhaven(GreyhavenPolicyProvider(), save_dir)
            await self._through_trial(h)
            await h.director.act3_confront_silas()
            await h.director.act4_defense(front="ritual")
            epilogue = await h.director.act5_epilogue()
            state = h.game.get_world_state()

        self.assertTrue(state["flags"]["town_saved"])
        self.assertTrue(state["flags"]["beacon_lit"])
        self.assertTrue(state["flags"]["aldric_confessed"])
        self.assertTrue(state["flags"]["silas_defeated"])
        self.assertEqual(state["goals"]["eileen"], ["成为灰港守灯人"])
        self.assertEqual(epilogue["final_lines"]["eileen"], "灯还亮着。")
        self.assertEqual(
            epilogue["final_lines"]["garen"], "莉亚还在，铁匠铺也会重新开张。"
        )

    async def test_missing_lea_fails_beacon_and_kills_garen(self):
        """不救莉亚导致灯不亮且格伦战死。"""
        with tempfile.TemporaryDirectory() as save_dir:
            h = await build_greyhaven(GreyhavenPolicyProvider(), save_dir)
            await self._through_trial(h, save_lea=False)
            await h.director.act4_defense(front="ritual")
            state = h.game.get_world_state()

        self.assertFalse(state["flags"]["beacon_lit"])
        self.assertFalse(state["flags"]["town_saved"])
        self.assertTrue(state["flags"]["garen_dead"])
        self.assertIn("garen", state["dead"])

    async def test_weak_evidence_discredits_player(self):
        """证据不足时玩家失去公信力。"""
        with tempfile.TemporaryDirectory() as save_dir:
            h = await build_greyhaven(GreyhavenPolicyProvider(), save_dir)
            await h.director.beacon_out()
            await h.director.mill_fire(save_lea=True)
            await h.director.act3_trial("expose")
            state = h.game.get_world_state()

        self.assertTrue(state["flags"]["player_discredited"])
        self.assertTrue(state["flags"]["silas_escaped"])
        self.assertFalse(state["flags"]["aldric_confessed"])

    async def test_silas_deal_prevents_town_saved(self):
        """与塞拉斯交易导致镇子无法得救。"""
        with tempfile.TemporaryDirectory() as save_dir:
            h = await build_greyhaven(GreyhavenPolicyProvider(), save_dir)
            await h.director.beacon_out()
            await h.director.mill_fire(save_lea=True)
            await h.director.next_day()
            await h.director.act2_silas_offer(accept=True)
            await h.director.act3_trial("silas")
            await h.director.act4_defense(front="ritual")
            state = h.game.get_world_state()

        self.assertTrue(state["flags"]["silas_deal"])
        self.assertFalse(state["flags"]["town_saved"])


if __name__ == "__main__":
    unittest.main()
