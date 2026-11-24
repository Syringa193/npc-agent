"""动作分发：中性响应 -> 游戏行为。

每个动作先过 gate 钩子（可被插件否决，fail-closed），
再交给游戏侧执行（游戏负责合理性检查：能不能走到、物品在不在）。
LLM 输出是不可信输入，永远不能绕过这两道检查直接驱动游戏。
"""

import logging

from interfaces import ActionContext, BoundaryHooks
from outbound.output_port import GameOutputPort
from conversation.actions import Action, Say
from conversation.events import EventStream
from conversation.types import RoleResponse
from conversation.turn_events import ActionExecuted, ActionRejected

log = logging.getLogger(__name__)


class ActionDispatcher:
    """把中性响应拆成动作，经过闸门后交给游戏执行。"""

    def __init__(
        self,
        game_output: GameOutputPort,
        boundary: BoundaryHooks,
        events: EventStream,
    ) -> None:
        """保存游戏输出端口、边界钩子与事件流。"""
        self._game_output = game_output
        self._boundary = boundary
        self._events = events

    async def dispatch(
        self, role_id: str, response: RoleResponse, turn_id: str = ""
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
                    ActionRejected(role_id, action, by="gate", turn_id=turn_id)
                )
                continue  # 被闸门否决
            if await self._game_output.execute(role_id, action):
                executed.append(action)
                await self._events.emit(
                    ActionExecuted(role_id, action, turn_id=turn_id)
                )
            else:
                log.warning("[%s] 游戏侧拒绝动作: %r", role_id, action)
                await self._events.emit(
                    ActionRejected(role_id, action, by="game", turn_id=turn_id)
                )
        return executed
