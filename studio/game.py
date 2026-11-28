"""Studio 的无引擎适配器：保存世界状态并记录所有输出动作。"""

from __future__ import annotations

import copy
from dataclasses import asdict, dataclass, field, is_dataclass
from typing import Any

from conversation.actions import Action, Say
from outbound.output_port import ActionResult


@dataclass(frozen=True)
class OutputRecord:
    """一次已执行输出的中立记录。"""

    sequence: int
    role_id: str
    action_type: str
    text: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    handle: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """导出为 UI 与存档可用的字典。"""
        return {
            "sequence": self.sequence,
            "role_id": self.role_id,
            "action_type": self.action_type,
            "text": self.text,
            "data": copy.deepcopy(self.data),
            "handle": self.handle,
        }


class StudioAdapter:
    """内存游戏适配器，不依赖控制台或真实引擎。"""

    def __init__(
        self,
        state: dict[str, Any] | None = None,
        role_views: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        """创建独立状态副本与空输出列表。"""
        self.state = copy.deepcopy(state or {})
        self.role_views = copy.deepcopy(role_views or {})
        self.outputs: list[OutputRecord] = []
        self.started = False
        self.stopped = False

    async def start(self) -> None:
        """标记适配器已启动。"""
        self.started = True

    async def stop(self) -> None:
        """标记适配器已停止。"""
        self.stopped = True

    async def execute(self, role_id: str, action: Action) -> ActionResult:
        """记录任意已注册动作，并为文本动作生成外部句柄。"""
        data = asdict(action) if is_dataclass(action) else {"value": repr(action)}
        text = action.text if isinstance(action, Say) else ""
        sequence = len(self.outputs) + 1
        self.outputs.append(
            OutputRecord(
                sequence=sequence,
                role_id=role_id,
                action_type=type(action).__name__,
                text=text,
                data=data,
                handle=f"studio:{sequence}",
            )
        )
        return ActionResult(True, handle=f"studio:{sequence}", data=data)

    def get_role_view(self, role_id: str) -> dict[str, Any] | None:
        """返回指定角色的已知游戏视图副本。"""
        view = self.role_views.get(role_id)
        return copy.deepcopy(view) if view is not None else None

    def get_world_state(self) -> dict[str, Any]:
        """返回调试用世界状态副本。"""
        return copy.deepcopy(self.state)

    def apply_state_update(self, updates: dict[str, Any]) -> None:
        """合并廉价状态更新。"""
        self.state.update(copy.deepcopy(updates))

    def export_state(self) -> dict[str, Any]:
        """导出世界状态、角色视图和输出记录。"""
        return {
            "state": copy.deepcopy(self.state),
            "role_views": copy.deepcopy(self.role_views),
            "outputs": [output.to_dict() for output in self.outputs],
        }

    def import_state(self, state: dict[str, Any]) -> None:
        """恢复适配器导出的状态。"""
        self.state = copy.deepcopy(state.get("state") or {})
        self.role_views = copy.deepcopy(state.get("role_views") or {})
        self.outputs = [
            OutputRecord(
                sequence=int(item["sequence"]),
                role_id=str(item["role_id"]),
                action_type=str(item["action_type"]),
                text=str(item.get("text", "")),
                data=copy.deepcopy(item.get("data") or {}),
                handle=item.get("handle"),
            )
            for item in state.get("outputs", [])
        ]
