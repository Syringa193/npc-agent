"""角色行为策略：上下文窗口与工具内循环约束。

这些策略属于 RoleProfile（静态行为），和 RoleCard（内容）分开：
content JSON 只提供参数，代码提供策略类型与默认值。记忆/检索等策略不内置，
由开发者通过 contributor / hooks 扩展。
"""

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ContextPolicy:
    """一个角色组装上下文时的窗口、开关与来源选择。

    窗口参数为 0 表示不限制；要完全关闭某类内容用对应的 include_* 开关。
    """

    history_window: int = 20
    max_prompt_chars: int | None = None
    allowed_sources: tuple[str, ...] | None = None
    include_secrets: bool = True
    include_goals: bool = True
    include_game_view: bool = True

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "ContextPolicy":
        data = data or {}
        allowed = data.get("allowed_sources")
        max_chars = data.get("max_prompt_chars")
        sources: tuple[str, ...] | None
        if allowed is None:
            sources = None
        elif isinstance(allowed, str):
            sources = (allowed,)
        else:
            sources = tuple(str(s) for s in allowed)
        return cls(
            history_window=max(0, int(data.get("history_window", 20))),
            max_prompt_chars=(
                max(0, int(max_chars)) if max_chars is not None else None
            ),
            allowed_sources=sources,
            include_secrets=bool(data.get("include_secrets", True)),
            include_goals=bool(data.get("include_goals", True)),
            include_game_view=bool(data.get("include_game_view", True)),
        )


@dataclass(frozen=True)
class ToolPolicy:
    """角色能调用的工具白名单与内循环约束；默认一个都不允许。"""

    allowed: frozenset[str] | None = frozenset()
    max_rounds: int = 3
    timeout_seconds: float = 10.0

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "ToolPolicy":
        data = data or {}
        raw = data.get("allowed")
        allowed: frozenset[str] | None
        if raw == "*":
            allowed = None
        elif raw is None:
            allowed = frozenset()
        elif isinstance(raw, str):
            allowed = frozenset({raw})
        else:
            allowed = frozenset(str(name) for name in raw)
        return cls(
            allowed=allowed,
            max_rounds=max(0, int(data.get("max_rounds", 3))),
            timeout_seconds=max(0.1, float(data.get("timeout_seconds", 10.0))),
        )

    def allows(self, name: str) -> bool:
        return self.allowed is None or name in self.allowed