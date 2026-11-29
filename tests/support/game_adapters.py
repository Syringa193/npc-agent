"""外层游戏适配器的参考实现。"""

from __future__ import annotations

import copy
from typing import Any

from conversation.actions import Action, Say
from conversation.role.types import GameView
from outbound.output_port import ActionResult
from tests.support.text_game import TextGame


class TextGameAdapter:
    """把控制台 TextGame 包装成显式的游戏适配器。"""

    def __init__(self, game: TextGame) -> None:
        """保存被适配的控制台游戏。"""
        self._game = game

    async def start(self) -> None:
        """控制台游戏无需启动资源。"""
        return None

    async def stop(self) -> None:
        """控制台游戏无需释放资源。"""
        return None

    async def execute(self, role_id: str, action: Action) -> ActionResult:
        """委托控制台游戏执行动作。"""
        return await self._game.execute(role_id, action)

    def get_role_view(self, role_id: str) -> GameView | None:
        """返回角色已知视图。"""
        return self._game.get_role_view(role_id)

    def get_world_state(self) -> dict[str, Any]:
        """返回调试用世界状态。"""
        return self._game.get_world_state()

    def apply_state_update(self, updates: dict[str, Any]) -> None:
        """应用廉价状态更新。"""
        self._game.apply_state_update(updates)

    def export_state(self) -> dict[str, Any]:
        """导出控制台游戏的状态与角色视图。"""
        return {
            "state": copy.deepcopy(self._game.state),
            "role_views": copy.deepcopy(self._game.role_views),
        }

    def import_state(self, state: dict[str, Any]) -> None:
        """恢复控制台游戏的状态与角色视图。"""
        self._game.state = copy.deepcopy(state.get("state") or {})
        self._game.role_views = copy.deepcopy(state.get("role_views") or {})


class HeadlessGameAdapter:
    """无控制台、无引擎依赖的内存游戏适配器。"""

    def __init__(self) -> None:
        """创建空世界状态与动作记录。"""
        self.state: dict[str, Any] = {}
        self.role_views: dict[str, dict[str, Any]] = {}
        self.received: list[tuple[str, Action]] = []
        self._revision = 0
        self.started = False
        self.stopped = False

    async def start(self) -> None:
        """标记适配器已启动。"""
        self.started = True

    async def stop(self) -> None:
        """标记适配器已停止。"""
        self.stopped = True

    async def execute(self, role_id: str, action: Action) -> ActionResult:
        """记录 Say 动作，其它动作返回明确拒绝。"""
        if not isinstance(action, Say):
            return ActionResult(False, "unsupported_action")
        self.received.append((role_id, action))
        return ActionResult(True, handle=f"say:{len(self.received)}")

    def get_role_view(self, role_id: str) -> GameView | None:
        """返回角色视图副本。"""
        view = self.role_views.get(role_id)
        if view is None:
            return None
        return GameView(role_id, str(self._revision), copy.deepcopy(view))

    def get_world_state(self) -> dict[str, Any]:
        """返回世界状态副本。"""
        return copy.deepcopy(self.state)

    def apply_state_update(self, updates: dict[str, Any]) -> None:
        """合并廉价状态更新。"""
        self.state.update(updates)
        self._revision += 1

    def export_state(self) -> dict[str, Any]:
        """导出内存游戏的状态与角色视图。"""
        return {
            "state": copy.deepcopy(self.state),
            "role_views": copy.deepcopy(self.role_views),
        }

    def import_state(self, state: dict[str, Any]) -> None:
        """恢复内存游戏的状态与角色视图。"""
        self.state = copy.deepcopy(state.get("state") or {})
        self.role_views = copy.deepcopy(state.get("role_views") or {})
