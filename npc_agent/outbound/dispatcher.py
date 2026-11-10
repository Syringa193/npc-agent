"""动作分发：中性响应 -> 游戏行为。

每个动作先过 gate 钩子（可被插件否决，fail-closed），
再交给游戏侧执行（游戏负责合理性检查：能不能走到、物品在不在）。
LLM 输出是不可信输入，永远不能绕过这两道检查直接驱动游戏。
"""

import logging

from npc_agent.outbound.port import GameOutputPort
from npc_agent.shared.actions import Action, NpcResponse, Say
from npc_agent.shared.hooks import HookBus
from npc_agent.shared.turn import ActionExecuted, ActionRejected

log = logging.getLogger(__name__)


class ActionDispatcher:
    def __init__(self, game: GameOutputPort, hooks: HookBus) -> None:
        self._game = game
        self._hooks = hooks

    async def dispatch(self, npc_id: str, response: NpcResponse) -> list[Action]:
        planned: list[Action] = []
        if response.say:
            planned.append(Say(response.say))
        planned.extend(response.actions)

        executed: list[Action] = []
        for action in planned:
            if not await self._hooks.gate("before_action_dispatch", (npc_id, action)):
                await self._hooks.emit(ActionRejected(npc_id, action, by="gate"))
                continue  # 被闸门否决
            if await self._game.execute(npc_id, action):
                executed.append(action)
                await self._hooks.emit(ActionExecuted(npc_id, action))
            else:
                log.warning("[%s] 游戏侧拒绝动作: %r", npc_id, action)
                await self._hooks.emit(ActionRejected(npc_id, action, by="game"))
        return executed