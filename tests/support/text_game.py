"""控制台测试引擎（demo/场景共用）：控制台输出 + 一个简单的世界状态字典。

它同时实现 inbound.GameInputPort（读状态）与 outbound.GameOutputPort（执行动作），
真实游戏把这两侧分别接到引擎 API 即可，三层核心无感。
received 列表记录成功执行的动作，供测试断言。"""

import copy
from typing import Any

from conversation.actions import Action, Say
from conversation.actions import Emote, MoveTo
from outbound.output_port import ActionResult


class TextGame:
    """控制台测试引擎：同时实现输入/输出端口。"""

    def __init__(
        self,
        role_names: dict[str, str],
        initial_state: dict[str, Any] | None = None,
    ) -> None:
        """保存角色名表、初始世界状态与已执行动作。"""
        self.names = role_names
        self.state: dict[str, Any] = initial_state or {
            "locations": ["village_square"],
            "role_locations": {},
        }
        self.received: list[tuple[str, Action]] = []
        self.role_views: dict[str, dict[str, Any]] = {}

    def get_world_state(self) -> dict[str, Any]:
        """世界真实状态：调试/UI 用，不直接进角色上下文。"""
        return copy.deepcopy(self.state)

    def get_role_view(self, role_id: str) -> dict[str, Any]:
        """该角色能感知到的状态视图，知识边界在这里收口。"""
        view = {
            "time_of_day": self.state.get("time_of_day"),
            "player_location": self.state.get("player_location"),
            "my_location": self.state.get("role_locations", {}).get(role_id),
        }
        view.update(copy.deepcopy(self.role_views.get(role_id, {})))
        return view

    def set_role_view(self, role_id: str, view: dict[str, Any]) -> None:
        """测试/场景用：追加该角色的感知视图；真实游戏由引擎提供。"""
        self.role_views[role_id] = copy.deepcopy(view)

    def apply_state_update(self, updates: dict[str, Any]) -> None:
        """应用廉价状态更新。"""
        self.state.update(updates)

    async def execute(self, role_id: str, action: Action) -> ActionResult:
        """执行中性动作，并用结构化回执说明拒绝原因。"""
        name = self.names.get(role_id, role_id)
        if isinstance(action, Say):
            print(f"  {name}: {action.text}")
        elif isinstance(action, Emote):
            print(f"  * {name} 做出「{action.name}」的动作")
        elif isinstance(action, MoveTo):
            # 游戏侧合理性检查：目标必须是已知地点或玩家
            valid = set(self.state.get("locations", [])) | {"player"} | set(self.names)
            if action.target not in valid:
                return ActionResult(False, "invalid_target")
            self.state.setdefault("role_locations", {})[role_id] = action.target
            print(f"  * {name} 走向 {action.target}")
        else:
            return ActionResult(False, "unknown_action")
        self.received.append((role_id, action))
        return ActionResult(True)
