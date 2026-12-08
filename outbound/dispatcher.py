"""动作分发：把 Runtime 已解析的 GameResponse 逐项交给游戏执行。

每个动作先过 fail-closed 边界闸门，再过游戏侧合理性检查；文本 say 也包装为
Say Action 走同一路径。分发不承诺批次原子性，拒绝项继续，执行异常向上传播。
"""

from __future__ import annotations

import copy
import logging
from dataclasses import asdict, is_dataclass

from conversation.actions import Action, Say
from conversation.role.protocols import StoreProtocol
from conversation.turn_events import ActionExecuted, ActionRejected
from conversation.types import ActionDispatchError, EventStream, GameResponse
from interfaces import ActionContext, BoundaryHooks
from outbound.output_port import ActionResult, GameOutputPort

log = logging.getLogger(__name__)


class ActionDispatcher:
    """把中性响应拆成动作，经过闸门后交给游戏执行。

    say 先包装为 Say，再按响应动作顺序逐项 gate→execute→事件；gate 拒绝继续
    后续动作，游戏拒绝记录原因，异常不吞掉。返回真正执行的 Action 列表。
    """

    def __init__(
        self,
        game_output: GameOutputPort,
        boundary: BoundaryHooks,
        events: EventStream,
        records: StoreProtocol | None = None,
    ) -> None:
        """保存游戏输出端口、边界钩子与事件流。"""
        self._game_output = game_output
        self._boundary = boundary
        self._events = events
        self._records = records
        self._stream_gate: dict[str, bool] = {}

    def _record_action(
        self,
        role_id: str,
        turn_id: str,
        action: Action,
        *,
        ok: bool,
        reason: str = "",
        handle: str | None = None,
        data: dict | None = None,
        action_id: str = "",
        trace_id: str = "",
    ) -> None:
        """记录动作执行事实；记录失败不改变游戏已经产生的结果。"""
        if self._records is None:
            return
        try:
            payload = (
                asdict(action)
                if is_dataclass(action)
                else {"value": repr(action)}
            )
            self._records.append(
                "action_result",
                {
                    "role_id": role_id,
                    "turn_id": turn_id,
                    "trace_id": trace_id,
                    "action_id": action_id,
                    "action_type": type(action).__name__,
                    "action": payload,
                    "ok": ok,
                    "reason": reason,
                    "handle": handle,
                    "data": copy.deepcopy(data or {}),
                },
            )
        except Exception:
            log.exception("[%s] 动作结果记录失败", role_id)

    def _record_intent(
        self,
        role_id: str,
        turn_id: str,
        action: Action,
        action_id: str,
        trace_id: str = "",
    ) -> None:
        """执行前记录动作意图，供崩溃恢复判断重跑或中断。"""
        if self._records is None:
            return
        try:
            self._records.append(
                "action_intent",
                {
                    "role_id": role_id,
                    "turn_id": turn_id,
                    "trace_id": trace_id,
                    "action_id": action_id,
                    "action_type": type(action).__name__,
                    "action": (
                        asdict(action)
                        if is_dataclass(action)
                        else {"value": repr(action)}
                    ),
                },
            )
        except Exception:
            log.exception("[%s] 动作意图记录失败", role_id)

    async def stream_say(
        self, role_id: str, text: str, turn_id: str = ""
    ) -> bool:
        """把一段台词增量交给游戏；首次增量先过边界闸门。

        返回 False 表示未流出（无流式端口、闸门拒绝或游戏拒绝）。流式输出一旦
        开始就不能撤回，因此只在首段执行一次动作闸门；未流出的台词仍会走最终
        完整 Say 的正常闸门与执行路径。
        """
        stream = getattr(self._game_output, "stream_say", None)
        if not callable(stream):
            return False
        key = turn_id or role_id
        allowed = self._stream_gate.get(key)
        action = Say(text)
        if allowed is None:
            stream_action_id = f"{turn_id}:stream" if turn_id else ""
            allowed = await self._boundary.before_action_dispatch(
                ActionContext(role_id, action, stream_action_id)
            )
            self._stream_gate[key] = allowed
            if not allowed:
                await self._events.emit(
                    ActionRejected(
                        role_id=role_id,
                        turn_id=turn_id,
                        action=action,
                        by="gate",
                    )
                )
                return False
        elif not allowed:
            return False
        try:
            outcome = await stream(role_id, text, turn_id)
        except Exception:
            log.exception("[%s] 流式台词交付失败", role_id)
            return False
        if not isinstance(outcome, ActionResult):
            log.error("[%s] 流式台词端口必须返回 ActionResult", role_id)
            return False
        if outcome.ok:
            return True
        await self._events.emit(
            ActionRejected(
                role_id=role_id,
                turn_id=turn_id,
                action=action,
                by="game",
                reason=outcome.reason,
            )
        )
        return False

    async def end_stream(self, role_id: str, turn_id: str = "") -> None:
        """清理一个回合的流式闸门记录；中断未交付时也调用。"""
        self._stream_gate.pop(turn_id or role_id, None)

    async def dispatch(
        self,
        role_id: str,
        response: GameResponse,
        turn_id: str = "",
        step: int = 0,
        trace_id: str = "",
    ) -> list[Action]:
        """依次检查并执行 say 与响应动作，返回实际执行项。

        Say 在动作列表中仍然只有一个完整项；若输出端口提供可选的 `stream_say`，
        只改变文本呈现方式，不改变执行事实、传播或历史。最终 dispatch 会清理
        本回合的流式闸门记录；已流式交付的台词不会再次出现在响应里。
        """
        self._stream_gate.pop(turn_id or role_id, None)
        planned: list[Action] = []
        if response.say:
            planned.append(Say(response.say))
        planned.extend(response.actions)

        executed: list[Action] = []
        for index, action in enumerate(planned):
            action_id = f"{turn_id}:step:{step}:action:{index}"
            self._record_intent(
                role_id, turn_id, action, action_id, trace_id=trace_id
            )
            if not await self._boundary.before_action_dispatch(
                ActionContext(role_id, action, action_id)
            ):
                await self._events.emit(
                    ActionRejected(
                        role_id=role_id,
                        turn_id=turn_id,
                        action=action,
                        by="gate",
                    )
                )
                self._record_action(
                    role_id,
                    turn_id,
                    action,
                    ok=False,
                    reason="gate",
                    action_id=action_id,
                    trace_id=trace_id,
                )
                continue
            try:
                stream_say = getattr(self._game_output, "stream_say", None)
                if isinstance(action, Say) and callable(stream_say):
                    outcome = await stream_say(role_id, action.text, turn_id)
                else:
                    outcome = await self._game_output.execute(role_id, action)
                if not isinstance(outcome, ActionResult):
                    raise TypeError("游戏输出端口必须返回 ActionResult")
            except Exception as exc:
                self._record_action(
                    role_id,
                    turn_id,
                    action,
                    ok=False,
                    reason=str(exc),
                    action_id=action_id,
                    trace_id=trace_id,
                )
                raise ActionDispatchError(
                    str(exc), executed=tuple(executed), failed_action=action
                ) from exc
            if outcome.ok:
                executed.append(action)
                await self._events.emit(
                    ActionExecuted(
                        role_id=role_id,
                        turn_id=turn_id,
                        action=action,
                        handle=outcome.handle,
                        data=copy.deepcopy(outcome.data),
                        action_id=action_id,
                    )
                )
                self._record_action(
                    role_id,
                    turn_id,
                    action,
                    ok=True,
                    handle=outcome.handle,
                    data=dict(outcome.data),
                    action_id=action_id,
                    trace_id=trace_id,
                )
            else:
                log.warning(
                    "[%s] 游戏侧拒绝动作: %r（%s）",
                    role_id,
                    action,
                    outcome.reason,
                )
                await self._events.emit(
                    ActionRejected(
                        role_id=role_id,
                        turn_id=turn_id,
                        action=action,
                        by="game",
                        reason=outcome.reason,
                    )
                )
                self._record_action(
                    role_id,
                    turn_id,
                    action,
                    ok=False,
                    reason=outcome.reason,
                    action_id=action_id,
                    trace_id=trace_id,
                )
        return executed
