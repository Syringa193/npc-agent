"""对话层统一出口：输出汇点协议 + 即时交付与观测。输出不再是图节点。

OutputSink 由输出层实现，把中性响应转成游戏能懂的动作；OutputGateway 负责
空输出跳过、交付失败补偿与观测事件。dispatch 被回合执行器同步 await：
先完成先输出，交付即最终结果，失败只能补偿（OutputDispatchFailed 是补偿的
观测入口）。文本与动作一样按回合原子交付。
"""

from __future__ import annotations

import itertools
import logging
from dataclasses import dataclass
from typing import Protocol

from conversation.actions import Action
from conversation.events import EventStream
from conversation.types import RoleResponse, TurnResult, TurnToken
from conversation.turn_events import (
    CompensationNeeded,
    OutputDispatchFailed,
    OutputDispatched,
    OutputQueued,
    OutputSkipped,
    TurnCompleted,
)

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class TurnOutput:
    """一个已提交回合交给输出网关的完整信封。"""

    token: TurnToken
    result: TurnResult


class OutputSink(Protocol):
    """对话层唯一的外部输出通道；输出层负责实现。

    交付是原子的：一次 dispatch 就是最终结果，失败只能发补偿事实。
    """

    async def dispatch(
        self, role_id: str, response: RoleResponse, turn_id: str = ""
    ) -> list[Action]:
        """把中性响应交给游戏，返回真正执行的动作。"""
        ...


class OutputGateway:
    """对话层统一出口：跳过空输出，交付失败时发补偿事实。"""

    def __init__(self, *, events: EventStream, output_sink: OutputSink) -> None:
        """绑定事件流与游戏输出汇点。"""
        self._events = events
        self._output_sink = output_sink
        self._sequence = itertools.count(1)

    async def dispatch(self, output: TurnOutput) -> list:
        """把一次回合输出交给游戏，并发出完整的输出观测事件。"""
        token = output.token
        result = output.result
        role_id = result.role_id
        response = result.response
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
                token.turn_seq,
            )
        )
        try:
            executed = await self._output_sink.dispatch(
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
