"""信号合同回归：PatchRole / 空输出跳过 / 逐事件紧急度（queue/abort）。"""

import asyncio
import tempfile
import unittest
from dataclasses import replace

from npc_agent.inbound import direct_event
from npc_agent.shared.inputs import PatchRole
from npc_agent.shared.intent import URGENCY_ABORT, URGENCY_QUEUE
from npc_agent.shared.llm_messages import LLMRequest, LLMResponse
from npc_agent.shared.turn import (
    InterruptRequested,
    OutputDispatched,
    OutputSkipped,
    RolePatched,
    TurnPhase,
    TurnSteered,
)
from scenarios.harness import build


class _GatedProvider:
    """第一次请求停在闸门上，让回合保持在运行态。"""

    def __init__(self) -> None:
        self.gate = asyncio.Event()
        self.calls = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.calls += 1
        await self.gate.wait()
        return LLMResponse(text='{"say": "话%d", "actions": []}' % self.calls)


class _SilentProvider:
    async def complete(self, request: LLMRequest) -> LLMResponse:
        return LLMResponse(text='{"say": null, "actions": []}')


class PatchRoleTest(unittest.IsolatedAsyncioTestCase):
    async def test_patch_updates_card_and_ignores_unknown_keys(self):
        with tempfile.TemporaryDirectory() as d:
            h = await build(save_dir=d)
            patched: list[RolePatched] = []
            h.events.on_event(RolePatched, lambda e: patched.append(e))
            role = h.roles.get("elder")

            result = await h.pipeline.submit(
                PatchRole(
                    "elder",
                    {"persona": "新性格", "goals": ["新目标"], "bogus": 1},
                    reason="test",
                )
            )
            self.assertIsNone(result)
            self.assertEqual(role.card.persona, "新性格")
            self.assertEqual(role.card.goals, ["新目标"])
            self.assertEqual(len(patched), 1)
            self.assertEqual(patched[0].fields, ("goals", "persona"))
            self.assertEqual(patched[0].reason, "test")

    async def test_patch_queue_config_refreshes_policy(self):
        with tempfile.TemporaryDirectory() as d:
            h = await build(save_dir=d)
            role_runtime = h.pipeline.runtime.get_role_runtime("elder")
            await h.pipeline.submit(
                PatchRole("elder", {"queue_config": {"max_pending": 3}})
            )
            self.assertEqual(role_runtime.queue_policy.max_pending, 3)
            scheduler = h.pipeline.runtime.scheduler
            self.assertEqual(
                scheduler.turns._queues["elder"].policy.max_pending, 3
            )

    async def test_patch_plugin_config_merges(self):
        with tempfile.TemporaryDirectory() as d:
            h = await build(save_dir=d)
            role = h.roles.get("elder")
            before = dict(role.card.plugin_config)
            await h.pipeline.submit(
                PatchRole("elder", {"plugin_config": {"custom_flag": True}})
            )
            self.assertTrue(role.card.plugin_config["custom_flag"])
            for key, value in before.items():
                self.assertEqual(role.card.plugin_config[key], value)


class EmptyOutputTest(unittest.IsolatedAsyncioTestCase):
    async def test_silent_turn_skips_dispatch(self):
        with tempfile.TemporaryDirectory() as d:
            h = await build(_SilentProvider(), save_dir=d)
            skipped: list = []
            dispatched: list = []
            h.events.on_event(OutputSkipped, lambda e: skipped.append(e))
            h.events.on_event(OutputDispatched, lambda e: dispatched.append(e))

            result = await h.pipeline.submit(direct_event("elder", "你好"))
            self.assertIsNotNone(result)
            self.assertFalse(result.spoke)
            self.assertEqual(len(skipped), 1)
            self.assertEqual(dispatched, [])
            elder_says = [a for rid, a in h.game.received if rid == "elder"]
            self.assertEqual(elder_says, [])


class UrgencyTest(unittest.IsolatedAsyncioTestCase):
    async def _wait_requesting(self, role_runtime):
        for _ in range(200):
            if role_runtime.turn.phase is TurnPhase.REQUESTING_LLM:
                return
            await asyncio.sleep(0.005)
        self.assertIs(role_runtime.turn.phase, TurnPhase.REQUESTING_LLM)

    async def test_queue_urgency_waits_instead_of_steering(self):
        with tempfile.TemporaryDirectory() as d:
            provider = _GatedProvider()
            h = await build(provider, save_dir=d)
            steered: list = []
            h.events.on_event(TurnSteered, lambda e: steered.append(e))
            role_runtime = h.pipeline.runtime.get_role_runtime("elder")

            first = asyncio.create_task(
                h.pipeline.submit(direct_event("elder", "第一句"))
            )
            await self._wait_requesting(role_runtime)

            second_event = replace(
                direct_event("elder", "第二句"), urgency=URGENCY_QUEUE
            )
            second = asyncio.create_task(h.pipeline.submit(second_event))
            await asyncio.sleep(0.02)
            provider.gate.set()

            result = await second
            await first
            self.assertIsNotNone(result)
            self.assertEqual(provider.calls, 2)
            self.assertEqual(steered, [])  # queue 不重载
            elder_says = [a for rid, a in h.game.received if rid == "elder"]
            self.assertEqual(len(elder_says), 2)  # 两回合各提交一次

    async def test_abort_urgency_cancels_running_turn(self):
        with tempfile.TemporaryDirectory() as d:
            provider = _GatedProvider()
            h = await build(provider, save_dir=d)
            interrupts: list = []
            h.events.on_event(InterruptRequested, lambda e: interrupts.append(e))
            role_runtime = h.pipeline.runtime.get_role_runtime("elder")

            first = asyncio.create_task(
                h.pipeline.submit(direct_event("elder", "第一句"))
            )
            await self._wait_requesting(role_runtime)

            second_event = replace(
                direct_event("elder", "第二句"), urgency=URGENCY_ABORT
            )
            second = asyncio.create_task(h.pipeline.submit(second_event))
            await asyncio.sleep(0.02)
            provider.gate.set()

            result = await second
            first_result = await first
            self.assertIsNotNone(result)
            self.assertIsNone(first_result)  # 第一回合被中止，未提交
            self.assertTrue(interrupts)
            elder_says = [a for rid, a in h.game.received if rid == "elder"]
            self.assertEqual(len(elder_says), 1)


class SteerMergeTest(unittest.IsolatedAsyncioTestCase):
    async def test_merge_helper_combines_all_reply_texts(self):
        with tempfile.TemporaryDirectory() as d:
            h = await build(save_dir=d)
            role_runtime = h.pipeline.runtime.get_role_runtime("elder")
            from npc_agent.shared.intent import TurnIntent

            merged = role_runtime._merge_steer_intents(
                [
                    TurnIntent.reply("elder", "第二句", "player"),
                    TurnIntent.reply("elder", "第三句", "player"),
                ]
            )
            self.assertEqual(merged.kind, "reply")
            self.assertIn("第二句", merged.trigger.description)
            self.assertIn("第三句", merged.trigger.description)

    async def test_same_batch_steer_keeps_every_input(self):
        with tempfile.TemporaryDirectory() as d:
            provider = _GatedProvider()
            h = await build(provider, save_dir=d)
            role_runtime = h.pipeline.runtime.get_role_runtime("elder")

            first = asyncio.create_task(
                h.pipeline.submit(direct_event("elder", "第一句"))
            )
            for _ in range(200):
                if role_runtime.turn.phase is TurnPhase.REQUESTING_LLM:
                    break
                await asyncio.sleep(0.005)

            # 同批次两条直接输入：累积进 steer 槽，重载时合并，不丢任何一条。
            second = asyncio.create_task(
                h.pipeline.submit_batch(
                    [
                        direct_event("elder", "第二句"),
                        direct_event("elder", "第三句"),
                    ]
                )
            )
            await asyncio.sleep(0.05)
            provider.gate.set()
            await second
            await first

            role = h.roles.get("elder")
            user_text = "\n".join(
                m.content for m in role.history if m.role == "user"
            )
            self.assertIn("第二句", user_text)
            self.assertIn("第三句", user_text)
            elder_says = [a for rid, a in h.game.received if rid == "elder"]
            self.assertEqual(len(elder_says), 1)  # 合并成一个回合提交


if __name__ == "__main__":
    unittest.main()