"""接口层：外部边界钩子。

这里只放输入层→对话层、对话层→输出层的干预点；对话层内部的输入/输出
节点不在这里。接口实现（游戏适配）通过这两个闸门控制边界。
"""

from __future__ import annotations

from collections.abc import Callable

from npc_agent.interfaces.types import ActionContext
from npc_agent.shared.hook_bus import HookBus
from npc_agent.shared.inputs import PerceivedEvent


class BoundaryHooks:
    def __init__(self) -> None:
        self._bus = HookBus()

    def on_event_received(self, fn: Callable) -> Callable[[], None]:
        return self._bus.on_gate("event_received", fn)

    async def event_received(self, event: PerceivedEvent) -> bool:
        return await self._bus.gate("event_received", event)

    def on_before_action_dispatch(self, fn: Callable) -> Callable[[], None]:
        return self._bus.on_gate("before_action_dispatch", fn)

    async def before_action_dispatch(self, context: ActionContext) -> bool:
        return await self._bus.gate("before_action_dispatch", context)
