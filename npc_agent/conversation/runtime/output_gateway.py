"""对话层统一出口：即时交付与观测。输出不再是图节点。

dispatch 被回合执行器同步 await：先完成先输出，交付即最终结果，
失败只能补偿（OutputDispatchFailed 是补偿的观测入口）。
"""

from __future__ import annotations

import itertools
import logging
from typing import TYPE_CHECKING

from npc_agent.conversation.runtime.plan import RuntimeOutput
from npc_agent.shared.events import EventStream
from npc_agent.shared.turn import (
    CompensationNeeded,
    OutputDispatched,
    OutputDispatchFailed,
    OutputQueued,
    OutputSkipped,
    TurnCompleted,
)

if TYPE_CHECKING:
    from npc_agent.shared.output_sink import OutputSink

log = logging.getLogger(__name__)


class OutputGateway:
    def __init__(self, *, events: EventStream, sink: "OutputSink") -> None:
        self._events = events
        self._sink = sink
        self._sequence = itertools.count(1)

    async def dispatch(self, output: RuntimeOutput) -> list:
        role_id = output.role_id
        response = output.response
        token = output.token
        result = output.result
        # 空输出（沉默且无动作）不打扰游戏：内部思考回合天然不交付。
        if not response.say and not response.actions:
            result.executed = []
            await self._events.emit(
                OutputSkipped(role_id, token.turn_id, "empty")
            )
            await self._events.emit(TurnCompleted(role_id, result))
            return []
        output_id = f"out:{next(self._sequence)}"
        await self._events.emit(
            OutputQueued(
                output_id,
                role_id,
                token.turn_id,
                token.cascade_id,
                token.turn_seq,
            )
        )
        try:
            executed = await self._sink.dispatch(
                role_id, response, turn_id=token.turn_id
            )
        except Exception as exc:
            log.exception("[%s] 输出交付失败", role_id)
            await self._events.emit(
                OutputDispatchFailed(output_id, role_id, token.turn_id, str(exc))
            )
            await self._events.emit(
                CompensationNeeded(
                    role_id,
                    "output_failed",
                    token.turn_id,
                    str(exc),
                    {"output_id": output_id},
                )
            )
            result.executed = []
            await self._events.emit(TurnCompleted(role_id, result))
            return []
        result.executed = executed
        await self._events.emit(
            OutputDispatched(output_id, role_id, token.turn_id, tuple(executed))
        )
        await self._events.emit(TurnCompleted(role_id, result))
        return executed