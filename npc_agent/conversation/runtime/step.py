"""固定相位的 step 引擎。

相位名固定，方便定位问题；一个 epoch 的波次数由实际激活/传播决定，
不是硬编码步数。插件只能在相位内增删工作，不能发明新相位。
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from npc_agent.conversation.plugins.types import StepPhase
from npc_agent.conversation.runtime.plan import EpochPlan
from npc_agent.shared.turn import EpochSettled

if TYPE_CHECKING:
    from npc_agent.conversation.runtime.runtime import ConversationRuntime


class StepEngine:
    def __init__(self, runtime: "ConversationRuntime") -> None:
        self._runtime = runtime
        self.phase = StepPhase.INGRESS
        self.epoch = 0
        self.waves = 0

    def begin(self, phase: str) -> int:
        self.phase = phase
        self.epoch = self._runtime.clock.current
        return self.epoch

    async def run_plan(self, plan: EpochPlan) -> list:
        runtime = self._runtime
        self.epoch = plan.epoch
        self.waves = 0

        self.begin(StepPhase.INGRESS)
        self.begin(StepPhase.PLAN)
        results = await asyncio.gather(
            *(
                runtime.deliver_inbound(
                    delivery, epoch=plan.epoch, cascade_id=plan.cascade_id
                )
                for delivery in plan.deliveries
            )
        )
        await runtime.wait_idle()
        self.begin(StepPhase.SETTLE)
        await runtime.events.emit(
            EpochSettled(plan.epoch, plan.cascade_id, self.waves)
        )
        return results

    def next_wave(self, phase: str = StepPhase.PROPAGATION) -> int:
        self.waves += 1
        self.epoch = self._runtime.clock.next_epoch()
        self.phase = phase
        return self.epoch

    def snapshot(self) -> dict:
        return {
            "phase": self.phase,
            "epoch": self.epoch,
            "waves": self.waves,
        }
