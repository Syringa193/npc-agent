"""回合内提议缓冲：工具只写这里，真正落账仍由最终提交门完成。"""

from __future__ import annotations

from conversation.role.types import RoleCard, RolePatch

_WRITABLE_FIELDS = frozenset({"card", "configs"})
_PROTECTED_CONFIG_KEYS = frozenset({"context", "plugin", "tool"})


class ProposalBuffer:
    """按角色保存待提交提议；每个回合最多接收固定数量。"""

    def __init__(self, max_per_turn: int = 8) -> None:
        """创建空缓冲并设置单回合上限。"""
        self._max_per_turn = max(1, int(max_per_turn))
        self._pending: dict[str, list[RolePatch]] = {}

    def append(self, role_id: str, patch: RolePatch) -> None:
        """追加一个非空提议；拒绝历史写入与非法字段。"""
        if not isinstance(patch, RolePatch) or not patch.updates:
            raise ValueError("提议必须是非空 RolePatch")
        for update in patch.updates:
            if update.field not in _WRITABLE_FIELDS:
                raise ValueError(f"proposal 不允许写入字段: {update.field}")
            if update.field == "card":
                if isinstance(update.value, dict):
                    unknown = set(update.value) - set(RoleCard.CONTENT_FIELDS)
                    if unknown:
                        raise ValueError(
                            "proposal 的 card 含未知字段: "
                            + ", ".join(sorted(unknown))
                        )
                elif not isinstance(update.value, RoleCard):
                    raise ValueError("proposal 的 card 必须是对象")
            if update.field == "configs":
                if not isinstance(update.value, dict):
                    raise ValueError("proposal 的 configs 必须是对象")
                protected = set(update.value) & _PROTECTED_CONFIG_KEYS
                if protected:
                    raise ValueError(
                        "proposal 不允许修改配置: "
                        + ", ".join(sorted(protected))
                    )
        pending = self._pending.setdefault(role_id, [])
        if len(pending) >= self._max_per_turn:
            raise ValueError(
                f"单回合提议不能超过 {self._max_per_turn} 条"
            )
        pending.append(patch)

    def pending(self, role_id: str) -> int:
        """返回该角色当前待提交提议数量。"""
        return len(self._pending.get(role_id, ()))

    def consume(self, role_id: str) -> tuple[RolePatch, ...]:
        """取出并清空该角色的待提交提议。"""
        return tuple(self._pending.pop(role_id, ()))

    def clear(self, role_id: str | None = None) -> None:
        """清空指定角色或全部角色的提议。"""
        if role_id is None:
            self._pending.clear()
        else:
            self._pending.pop(role_id, None)


__all__ = ["ProposalBuffer"]

