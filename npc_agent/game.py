"""参考游戏引擎（demo 用，可替换）：控制台输出 + 一个简单的世界状态字典。

它同时实现 inbound.GameInputPort（读状态）与 outbound.GameOutputPort（执行动作），
真实游戏把这两侧分别接到引擎 API 即可，三层核心无感。
received 列表记录成功执行的动作，供测试断言。
"""

import copy
from typing import Any

from npc_agent.shared.actions import Action, Emote, MoveTo, Say


class TextGame:
    def __init__(
        self,
        npc_names: dict[str, str],
        initial_state: dict[str, Any] | None = None,
    ) -> None:
        self.names = npc_names
        self.state: dict[str, Any] = initial_state or {
            "locations": ["village_square"],
            "npc_locations": {},
        }
        self.received: list[tuple[str, Action]] = []

    def get_state(self) -> dict[str, Any]:
        return copy.deepcopy(self.state)

    def apply_state_update(self, updates: dict[str, Any]) -> None:
        self.state.update(updates)

    async def execute(self, npc_id: str, action: Action) -> bool:
        name = self.names.get(npc_id, npc_id)
        if isinstance(action, Say):
            print(f"  {name}: {action.text}")
        elif isinstance(action, Emote):
            print(f"  * {name} 做出「{action.name}」的动作")
        elif isinstance(action, MoveTo):
            # 游戏侧合理性检查：目标必须是已知地点或玩家
            valid = set(self.state.get("locations", [])) | {"player"} | set(self.names)
            if action.target not in valid:
                return False
            self.state.setdefault("npc_locations", {})[npc_id] = action.target
            print(f"  * {name} 走向 {action.target}")
        else:
            return False  # 未知动作类型，fail-closed
        self.received.append((npc_id, action))
        return True