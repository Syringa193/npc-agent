"""对话层统一出口：输出汇点协议 + 即时交付与观测。输出不再是图节点。

OutputSink 由输出层实现，把中性响应转成游戏能懂的动作；OutputGateway 负责
空输出跳过、交付失败补偿与观测事件。dispatch 被回合执行器同步 await：
先完成先输出，交付即最终结果，失败只能补偿（OutputDispatchFailed 是补偿的
观测入口）。文本与动作属于同一 Turn 的逻辑输出，不承诺跨回合物理串行。
"""

from __future__ import annotations

import copy
import itertools
import logging
from dataclasses import dataclass
from typing import Any, Protocol

from conversation.actions import Action
from conversation.event_stream import EventStream
from conversation.role.recording import to_jsonable
from conversation.role.types import RecordStore, TurnProduct, TurnToken
from conversation.types import (
    ActionDispatchError,
    Effect,
    GameResponse,
    TurnResult,
)
from conversation.turn_events import (
    CompensationNeeded,
    OutputDispatchFailed,
    OutputDispatched,
    OutputQueued,
    OutputSkipped,
)

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class TurnOutput:
    """一个已提交回合交给输出网关的完整信封。"""

    token: TurnToken
    result: TurnResult


@dataclass(frozen=True)
class ResolvedTurnProduct:
    """Runtime 已解析动作与效果、可提交交付的回合产物。"""

    product: TurnProduct
    response: GameResponse
    effects: tuple[Effect, ...]


class OutputSink(Protocol):
    """对话层唯一的外部输出通道，一次 dispatch 逻辑交付一个 Turn。

    实现可逐项 await，因此不承诺跨回合物理连续；中途失败应抛 ActionDispatchError，
    携带已经确认的执行前缀，便于网关保留事实并补偿。
    """

    async def dispatch(
        self, role_id: str, response: GameResponse, turn_id: str = ""
    ) -> list[Action]:
        """把中性响应交给游戏，返回真正执行的动作。"""
        ...


class OutputGateway:
    """对话层统一出口：跳过空输出，交付失败时发补偿事实。"""

    def __init__(
        self,
        *,
        events: EventStream,
        output_sink: OutputSink,
        records: RecordStore,
    ) -> None:
        """绑定事件流、记录存储与游戏输出汇点。"""
        self._events = events
        self._output_sink = output_sink
        self._records = records
        self._sequence = itertools.count(1)

    def _record(self, kind: str, output_id: str, result: TurnResult, **extra: Any) -> None:
        """记录输出阶段事实。"""
        try:
            self._records.append(
                kind,
                to_jsonable(
                    {
                        "role_id": result.role_id,
                        "turn_id": result.turn_id,
                        "output_id": output_id,
                        "say": result.response.say,
                        **extra,
                    }
                ),
            )
        except Exception:
            log.exception("[%s] 输出记录失败: %s", result.role_id, kind)

    async def dispatch(self, output: TurnOutput) -> list:
        """把一次回合输出交给游戏，并发出完整的输出观测事件。"""
        token = output.token
        result = output.result
        role_id = result.role_id
        response = result.response
        # 空输出（沉默且无动作）不打扰游戏：内部思考回合天然不交付。
        if not response.say and not response.actions:
            result.executed = []
            self._record("output_skipped", "", result, reason="empty")
            await self._events.emit(
                OutputSkipped(role_id, token.turn_id, "empty")
            )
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
                role_id, copy.deepcopy(response), turn_id=token.turn_id
            )
        except ActionDispatchError as exc:
            log.exception("[%s] 输出交付失败", role_id)
            executed = copy.deepcopy(list(exc.executed))
            failed_action = copy.deepcopy(exc.failed_action)
            result.executed = executed
            self._record(
                "output_dispatch_failed",
                output_id,
                result,
                error=str(exc),
                executed=len(executed),
            )
            await self._events.emit(
                OutputDispatchFailed(
                    output_id,
                    role_id,
                    token.turn_id,
                    str(exc),
                    tuple(copy.deepcopy(executed)),
                    failed_action,
                )
            )
            await self._events.emit(
                CompensationNeeded(
                    role_id=role_id,
                    turn_id=token.turn_id,
                    kind="output_failed",
                    reason=str(exc),
                    payload={
                        "output_id": output_id,
                        "executed": copy.deepcopy(executed),
                        "failed_action": copy.deepcopy(failed_action),
                    },
                )
            )
            return executed
        except Exception as exc:
            log.exception("[%s] 输出交付失败", role_id)
            self._record(
                "output_dispatch_failed",
                output_id,
                result,
                error=str(exc),
                executed=0,
            )
            await self._events.emit(
                OutputDispatchFailed(output_id, role_id, token.turn_id, str(exc))
            )
            await self._events.emit(
                CompensationNeeded(
                    role_id=role_id,
                    turn_id=token.turn_id,
                    kind="output_failed",
                    reason=str(exc),
                    payload={"output_id": output_id},
                )
            )
            result.executed = []
            return []
        result.executed = copy.deepcopy(list(executed))
        self._record(
            "output_dispatched",
            output_id,
            result,
            executed=len(executed),
        )
        await self._events.emit(
            OutputDispatched(
                output_id,
                role_id,
                token.turn_id,
                tuple(copy.deepcopy(executed)),
            )
        )
        return result.executed
