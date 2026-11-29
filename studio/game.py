"""Studio 的无引擎适配器：保存世界状态并记录所有输出动作。"""

from __future__ import annotations

import copy
from dataclasses import asdict, dataclass, field, is_dataclass
from typing import Any

from conversation.actions import Action, Say
from conversation.role.types import GameView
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
        return GameView(
            role_id,
            str(self._revision),
            self._public_view_data(view),
        )

    def memory_view(self, role_id: str) -> dict[str, Any]:
        """返回记忆模块需要的完整私有上下文。"""
        return copy.deepcopy(self._merged_view_data(self.role_views.get(role_id, {})))

    @staticmethod
    def _merged_view_data(view: dict[str, Any]) -> dict[str, Any]:
        """合并平面字段与 _memory，兼容两种项目配置。"""
        memory = view.get("_memory")
        merged = {**view, **memory} if isinstance(memory, dict) else dict(view)
        merged.pop("_memory", None)
        return merged

    @classmethod
    def _public_view_data(cls, view: dict[str, Any]) -> dict[str, Any]:
        """移除只供记忆模块使用的私有事实槽。"""
        return {
            key: value
            for key, value in cls._merged_view_data(view).items()
            if key not in {"secrets", "events", "summaries"}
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

    def get_world_state(self) -> dict[str, Any]:
        """返回调试用世界状态副本。"""
        return copy.deepcopy(self.state)

    def apply_state_update(self, updates: dict[str, Any]) -> None:
        """合并廉价状态更新并推进视图版本。"""
        self.state.update(copy.deepcopy(updates))
        self._revision += 1

    def export_state(self) -> dict[str, Any]:
        """导出世界状态、角色视图和输出记录。"""
        return {
            "state": copy.deepcopy(self.state),
            "role_views": copy.deepcopy(self.role_views),
            "revision": self._revision,
            "outputs": [output.to_dict() for output in self.outputs],
        }

    def import_state(self, state: dict[str, Any]) -> None:
        """恢复适配器导出的状态。"""
        self.state = copy.deepcopy(state.get("state") or {})
        self.role_views = copy.deepcopy(state.get("role_views") or {})
        self._revision = int(state.get("revision", 0))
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
