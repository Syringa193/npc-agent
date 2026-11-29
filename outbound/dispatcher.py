"""动作分发：把 Runtime 已解析的 GameResponse 逐项交给游戏执行。

每个动作先过 fail-closed 边界闸门，再过游戏侧合理性检查；文本 say 也包装为
Say Action 走同一路径。分发不承诺批次原子性，拒绝项继续，执行异常向上传播。
"""

import copy
import logging
from dataclasses import asdict, is_dataclass

from conversation.actions import Action, Say
from conversation.event_stream import EventStream
from conversation.role.types import RecordStore
from conversation.types import ActionDispatchError, GameResponse
from conversation.turn_events import ActionExecuted, ActionRejected
from interfaces import ActionContext, BoundaryHooks
from outbound.output_port import GameOutputPort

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
        records: RecordStore | None = None,
    ) -> None:
        """保存游戏输出端口、边界钩子与事件流。"""
        self._game_output = game_output
        self._boundary = boundary
        self._events = events
        self._records = records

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

    async def dispatch(
        self, role_id: str, response: GameResponse, turn_id: str = ""
    ) -> list[Action]:
        """依次检查并执行 say 与响应动作，返回实际执行项。"""
        planned: list[Action] = []
        if response.say:
            planned.append(Say(response.say))
        planned.extend(response.actions)

        executed: list[Action] = []
        for action in planned:
            if not await self._boundary.before_action_dispatch(
                ActionContext(role_id, action)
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
                    role_id, turn_id, action, ok=False, reason="gate"
                )
                continue
            try:
                outcome = await self._game_output.execute(role_id, action)
            except Exception as exc:
                self._record_action(
                    role_id, turn_id, action, ok=False, reason=str(exc)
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
                        data=dict(outcome.data),
                    )
                )
                self._record_action(
                    role_id,
                    turn_id,
                    action,
                    ok=True,
                    handle=outcome.handle,
                    data=dict(outcome.data),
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
                )
        return executed
