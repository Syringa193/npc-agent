"""Studio 的无引擎适配器：保存世界状态并记录所有输出动作。"""

from __future__ import annotations

import copy
from dataclasses import asdict, dataclass, field, is_dataclass
from typing import Any

from conversation.actions import Action, Say
from conversation.types import GameView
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

    def get_role_view(self, role_id: str) -> GameView | None:
        """返回指定角色的已知游戏视图快照。"""
        view = self.role_views.get(role_id)
        if view is None:
            return None
        return GameView(role_id, self._public_view_data(view))

    @staticmethod
    def _public_view_data(view: dict[str, Any]) -> dict[str, Any]:
        """移除只供内部使用的私有事实槽。"""
        return {
            key: value
            for key, value in view.items()
            if key not in {"_memory", "secrets", "events", "summaries"}
        }

    def restore_outputs(self, records: list[dict[str, Any]]) -> None:
        """从已成功的 action_result 记录重建输出视图。"""
        outputs = []
        sequence = 0
        for record in records:
            if not record.get("ok"):
                continue
            sequence += 1
            data = record.get("action")
            action_type = str(record.get("action_type", "Action"))
            text = ""
            if action_type == "Say" and isinstance(data, dict):
                text = str(data.get("text", ""))
            outputs.append(
                OutputRecord(
                    sequence=sequence,
                    role_id=str(record.get("role_id", "")),
                    action_type=action_type,
                    text=text,
                    data=copy.deepcopy(data if isinstance(data, dict) else {"value": data}),
                    handle=record.get("handle"),
                )
            )
        self.outputs = outputs

    def forget_role(self, role_id: str) -> None:
        """删除角色的游戏视图；角色删除后旧视图不得随导出或重建回流。"""
        self.role_views.pop(role_id, None)

    def get_world_state(self) -> dict[str, Any]:
        """返回调试用世界状态副本。"""
        return copy.deepcopy(self.state)

    def export_state(self) -> dict[str, Any]:
        """导出世界状态与角色视图；输出由记录流单独重建。"""
        return {
            "state": copy.deepcopy(self.state),
            "role_views": copy.deepcopy(self.role_views),
        }

    def import_state(self, state: dict[str, Any]) -> None:
        """恢复适配器导出的世界状态与角色视图。"""
        self.state = copy.deepcopy(state.get("state") or {})
        self.role_views = copy.deepcopy(state.get("role_views") or {})
