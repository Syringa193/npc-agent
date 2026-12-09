"""对话层统一出口：即时交付、提交前台词投影与观测。

OutputSink 由输出层实现，把中性响应转成游戏能懂的动作；OutputGateway 负责
空输出跳过、交付失败补偿与观测事件。dispatch 被回合执行器同步 await：
先完成先输出，交付即最终结果，失败只能补偿（OutputDispatchFailed 是补偿的
观测入口）。文本与动作属于同一 step 的逻辑输出，不承诺跨回合物理串行。
开启 stream_say 时，提交前可先投影台词增量；最终 dispatch 用 say_already_streamed
去重，并把已流出的 Say 计入执行事实。StepOutput 是本模块的输出信封；
ResolvedStep 在 runtime/turn.py；OutputSink 合同在 conversation/types.py。
"""

from __future__ import annotations

import copy
import inspect
import itertools
import logging
from dataclasses import dataclass
from typing import Any

from conversation.actions import Say
from conversation.role.protocols import StoreProtocol
from conversation.role.types import TurnToken, to_jsonable
from conversation.types import (
    ActionDispatchError,
    EventStream,
    OutputSink,
    StepResult,
)
from conversation.turn_events import (
    ActionExecuted,
    CompensationNeeded,
    OutputDispatchFailed,
    OutputDispatched,
    OutputQueued,
    OutputSkipped,
)

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class StepOutput:
    """一个已提交 step 交给输出网关的完整信封。

    streamed_say 是提交前已经流出的台词前缀；最终 dispatch 只交付未流出的后缀。
    前缀不可撤回：若完整 say 与前缀不一致，仍以完整 say 为准，前缀只用于去重。
    """

    token: TurnToken
    result: StepResult
    say_already_streamed: bool = False
    streamed_say: str = ""


class OutputGateway:
    """对话层统一出口：跳过空输出，交付失败时发补偿事实。"""

    def __init__(
        self,
        *,
        events: EventStream,
        output_sink: OutputSink,
        records: StoreProtocol,
    ) -> None:
        """绑定事件流、记录存储与游戏输出汇点。"""
        self._events = events
        self._output_sink = output_sink
        self._records = records
        self._sequence = itertools.count(1)

    async def stream_say(self, token: TurnToken, text: str) -> bool:
        """把提交前的台词增量交给输出汇点；不支持或失败时返回 False。"""
        stream = getattr(self._output_sink, "stream_say", None)
        if not callable(stream):
            return False
        try:
            return bool(await stream(token.role_id, text, token.turn_id))
        except Exception:
            log.exception("[%s] 流式台词交付失败", token.role_id)
            return False

    async def end_stream(self, token: TurnToken) -> None:
        """结束一个回合的流式状态；支持该能力的汇点自行清理。"""
        close = getattr(self._output_sink, "end_stream", None)
        if not callable(close):
            return
        try:
            result = close(token.role_id, token.turn_id)
            if inspect.isawaitable(result):
                await result
        except Exception:
            log.exception("[%s] 清理流式输出状态失败", token.role_id)

    async def dispatch(self, output: StepOutput) -> list[Any]:
        """把一次回合输出交给游戏，并发出完整的输出观测事件。

        say_already_streamed 时最终汇点只执行动作；已增量交付的 Say 仍作为已执行动作
        进入结果、事件与传播事实，但不会第二次调用游戏输出端口。
        """
        token = output.token
        result = output.result
        role_id = token.role_id
        response = result.response
        # 空输出（沉默且无动作）不打扰游戏：内部思考回合天然不交付。
        if not response.say and not response.actions:
            result.executed = []
            self._record("output_skipped", "", token, result, reason="empty")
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
        streamed_prefix = output.streamed_say
        if not streamed_prefix and output.say_already_streamed:
            streamed_prefix = response.say or ""
        streamed_say = (
            Say(streamed_prefix)
            if streamed_prefix and response.say
            else None
        )
        dispatch_response = copy.deepcopy(response)
        if streamed_say is not None:
            if response.say == streamed_prefix:
                dispatch_response.say = None
            elif response.say.startswith(streamed_prefix):
                dispatch_response.say = response.say[len(streamed_prefix):]
            await self._events.emit(
                ActionExecuted(
                    role_id=role_id,
                    turn_id=token.turn_id,
                    action=copy.deepcopy(streamed_say),
                    handle="streamed",
                    data={"streamed": True},
                )
            )
        try:
            executed = await self._output_sink.dispatch(
                role_id,
                dispatch_response,
                turn_id=token.turn_id,
                step=result.step_index,
                trace_id=token.trace_id,
            )
        except Exception as exc:
            log.exception("[%s] 输出交付失败", role_id)
            if isinstance(exc, ActionDispatchError):
                executed = copy.deepcopy(list(exc.executed))
                failed_action = copy.deepcopy(exc.failed_action)
            else:
                executed = []
                failed_action = None
            if streamed_say is not None:
                executed = [copy.deepcopy(streamed_say), *executed]
            result.executed = executed
            self._record(
                "output_dispatch_failed",
                output_id,
                token,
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
            payload: dict[str, Any] = {
                "output_id": output_id,
                "executed": copy.deepcopy(executed),
            }
            if isinstance(exc, ActionDispatchError):
                payload["failed_action"] = failed_action
            await self._events.emit(
                CompensationNeeded(
                    role_id=role_id,
                    turn_id=token.turn_id,
                    kind="output_failed",
                    reason=str(exc),
                    payload=payload,
                )
            )
            return executed
        if streamed_say is not None:
            executed = [copy.deepcopy(streamed_say), *list(executed)]
        result.executed = copy.deepcopy(list(executed))
        self._record(
            "output_dispatched",
            output_id,
            token,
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

    def _record(
        self,
        kind: str,
        output_id: str,
        token: TurnToken,
        result: StepResult,
        **extra: Any,
    ) -> None:
        """记录输出阶段事实。"""
        try:
            self._records.append(
                kind,
                to_jsonable(
                    {
                        "role_id": token.role_id,
                        "turn_id": token.turn_id,
                        "output_id": output_id,
                        "say": result.response.say,
                        **extra,
                    }
                ),
            )
        except Exception:
            log.exception("[%s] 输出记录失败: %s", token.role_id, kind)
