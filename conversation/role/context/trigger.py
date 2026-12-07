"""本轮触发处理：尾部消息渲染与触发观察的历史投影排除。

触发原因由投递方写入 payload，呈现方式由投递方单独声明；Role 不解释信息类别。
trigger 内容与尾部位置在压缩后必须保持不变。
"""

from __future__ import annotations

from typing import Any

from conversation.role.protocols import ContextRolePort
from conversation.role.types import (
    ContextPolicy,
    HistoryEntry,
    Message,
    RoleCard,
    trigger_text,
)


class TriggerHistoryView:
    """本轮上下文使用的历史过滤视图；只隐藏触发观察，不改活角色。"""

    def __init__(self, role: ContextRolePort, exclude_seq: int) -> None:
        """保存原角色与要排除的记录序号。"""
        self._role = role
        self._exclude_seq = exclude_seq

    @property
    def id(self) -> str:
        """角色 id。"""
        return self._role.id

    @property
    def card(self) -> RoleCard:
        """角色卡只读视图。"""
        return self._role.card

    @property
    def context_policy(self) -> ContextPolicy:
        """角色上下文策略。"""
        return self._role.context_policy

    def history_snapshot(
        self, limit: int | None = None
    ) -> tuple[HistoryEntry, ...]:
        """返回排除触发观察后的历史快照，limit 最后应用。

        排除至多一条，因此把窗口下推为 limit+1 后再过滤，避免为同一条
        触发观察深拷贝整段历史。
        """
        if limit is not None and limit <= 0:
            return ()
        raw_limit = None if limit is None else limit + 1
        entries = tuple(
            entry
            for entry in self._role.history_snapshot(raw_limit)
            if entry.seq != self._exclude_seq
        )
        if limit is None:
            return entries
        return entries[-limit:]

    def response_schema(self) -> dict:
        """角色模型输出 schema。"""
        return self._role.response_schema()


def render_trigger(
    payload: dict[str, Any],
    message_role: str = "system",
    *,
    consumed_keys: frozenset[str] | set[str] = frozenset(),
) -> list[Message]:
    """把本次回合的触发原因渲染成尾部消息。

    consumed_keys 是已由专属来源呈现的键（与来源同名），尾部不再重复投影；
    actions/effects 等没有专属来源的开放键仍按 JSON 附后。
    """
    visible = {
        key: value
        for key, value in payload.items()
        if key not in consumed_keys
    }
    text = trigger_text(visible)
    if message_role == "user":
        return [Message("user", text)]
    return [
        Message(
            "system",
            f"[本轮触发]\n{text}\n\n"
            "你可以选择回应，也可以保持沉默（say 为 null）。",
        )
    ]


__all__ = ["TriggerHistoryView", "render_trigger"]
