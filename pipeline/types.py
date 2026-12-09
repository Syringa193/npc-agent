"""pipeline 高层对话结果：面向游戏与工作台的中性回执。

InteractionResult 只描述“这次动词是否送达、原因与主角色的回合结果”，
不暴露 Effect/回执/路由等对话层内部对象。台词属性取实际执行过的 Say，
沉默或被闸门拒绝时为空串。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from conversation.actions import Say
from conversation.types import TurnResult


@dataclass(frozen=True)
class RoleChange:
    """一次角色字段变更；accepted=False 时 value 为空、reason 说明拒绝原因。"""

    field: str
    value: Any
    accepted: bool
    reason: str = ""


@dataclass(frozen=True)
class InteractionResult:
    """一次高层对话动词的结果：目标角色、送达状态、原因与可选回合。

    changes 汇总本次调用关联回合实际提交与写入边界拒绝的角色字段变更；
    没有回合、history 追加或被过滤的越界更新不会作为字段变更返回。
    """

    role_id: str
    delivered: bool
    reason: str = ""
    turn: TurnResult | None = None
    changes: tuple[RoleChange, ...] = ()

    @property
    def replied(self) -> bool:
        """目标是否完成了一次实际执行台词的回合。"""
        return self.turn is not None and self.turn.spoke

    @property
    def say(self) -> str:
        """目标回合实际执行的台词拼接；没有回合或未执行台词时为空串。"""
        if self.turn is None:
            return ""
        return "\n".join(
            action.text
            for action in self.turn.executed
            if isinstance(action, Say) and action.text
        )


__all__ = ["InteractionResult", "RoleChange"]
