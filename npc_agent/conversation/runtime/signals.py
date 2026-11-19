"""外部信号入口：runtime 是对话层唯一的接收者与分流者。

一批信号可以混合控制面、状态、数据面；runtime 先处理控制/状态，再为数据面
开一个 epoch + cascade，生成 EpochPlan 交给 StepEngine。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

from npc_agent.conversation.runtime.plan import Delivery, EpochPlan
from npc_agent.shared.intent import URGENCY_BARRIER
from npc_agent.shared.inputs import (
    DespawnRole,
    Interrupt,
    PatchRole,
    PerceivedEvent,
    SetStartMode,
    StateUpdate,
    UpdateEdge,
)
from npc_agent.shared.turn import (
    BatchReceived,
    PlanBuilt,
    StateUpdated,
    TurnResult,
    TurnVetoed,
)

if TYPE_CHECKING:
    from npc_agent.conversation.runtime.runtime import ConversationRuntime

log = logging.getLogger(__name__)


class SignalRouter:
    def __init__(self, runtime: "ConversationRuntime") -> None:
        self._runtime = runtime
        self._handlers: dict[type, Callable] = {
            StateUpdate: self._apply_state_update,
            SetStartMode: runtime.control.set_start_mode,
            DespawnRole: runtime.control.despawn,
            Interrupt: runtime.control.interrupt,
            UpdateEdge: runtime.control.update_edge,
            PatchRole: runtime.control.patch_role,
        }

    async def _apply_state_update(self, event: StateUpdate):
        game_input = getattr(self._runtime, "game_input", None)
        if game_input is not None:
            game_input.apply_state_update(event.updates)
        await self._runtime.events.emit(
            StateUpdated(tuple(str(k) for k in event.updates))
        )
        return None

    def register_handler(self, event_type: type, handler: Callable) -> None:
        self._handlers[event_type] = handler

    async def submit_batch(self, events: list) -> list[TurnResult | None]:
        events = list(events)
        results: list[TurnResult | None] = [None] * len(events)
        data: list[tuple[int, PerceivedEvent]] = []
        data_count = sum(1 for e in events if isinstance(e, PerceivedEvent))
        await self._runtime.events.emit(
            BatchReceived(len(events), data_count, len(events) - data_count)
        )

        # 控制面/状态先行，立即生效，不进数据面串行锁。
        for index, event in enumerate(events):
            if isinstance(event, PerceivedEvent):
                data.append((index, event))
                continue
            handler = self._handlers.get(type(event))
            if handler is None:
                log.warning("未知入站事件: %r", event)
                continue
            result = handler(event)
            if inspect.isawaitable(result):
                result = await result
            results[index] = result

        accepted: list[tuple[int, PerceivedEvent]] = []
        for index, event in data:
            if await self._runtime.boundary.event_received(event):
                accepted.append((index, event))
            else:
                await self._runtime.events.emit(
                    TurnVetoed(event.role_id, event.description)
                )
        if not accepted:
            return results

        # barrier 档：先等在场工作 settle 再开 epoch，barrier 批次彼此串行。
        # 默认档不进锁，保持并发，使新直接输入能原地重载在途回合（steer）。
        barrier = any(
            event.urgency == URGENCY_BARRIER for _, event in accepted
        )
        if barrier:
            async with self._runtime._epoch_lock:
                await self._runtime.wait_idle()
                await self._run_data_epoch(accepted, results)
        else:
            await self._run_data_epoch(accepted, results)
        return results

    async def _run_data_epoch(self, accepted: list, results: list) -> None:
        cascade_id = await self._runtime.open_cascade()
        epoch = cascade_id
        deliveries = []
        for index, event in accepted:
            reply = asyncio.get_running_loop().create_future()
            deliveries.append(
                Delivery(
                    target_id=event.role_id,
                    event=event,
                    reply=reply,
                )
            )
        plan = EpochPlan(
            epoch=epoch, cascade_id=cascade_id, deliveries=deliveries
        )
        await self._runtime.events.emit(
            PlanBuilt(
                epoch,
                cascade_id,
                tuple(event.role_id for _, event in accepted),
            )
        )
        turn_results = await self._runtime.step.run_plan(plan)
        for (index, _), result in zip(accepted, turn_results):
            results[index] = result
        await self._runtime.wait_idle()