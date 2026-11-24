"""角色纯模型与协议：角色卡、跨层只读视图、角色策略、上下文来源契约、工具钩子载荷。

这里只放无运行时行为的 DTO/协议；上下文组装在 context/builder.py，
档案装配在 profile.py，角色门面在 role.py。
`RoleView` 是 role 域对外的唯一读取合同；`Role.history_snapshot()` 只用于
显式的全量历史查询（存档、诊断），不暴露可变的 history 容器。
记忆/信念/关系等扩展状态由 hooks/contributor 提供，核心不内置。
工具钩子载荷（ToolCallContext/ToolExchange）只属 role 域，故在此而非 conversation 根合同模块。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from conversation.types import (
    ContextBlock,
    Message,
    RoleResponse,
    StabilityTier,
    ToolCall,
    ToolResult,
    TurnToken,
)

if TYPE_CHECKING:
    from conversation.role.protocols import ContextRolePort


@dataclass(frozen=True)
class RoleCard:
    """一个角色的稳定身份、默认对话内容与开放数据。"""

    id: str
    name: str = ""
    persona: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    goals: tuple[str, ...] = ()
    secrets: tuple[str, ...] = ()
    fallback_lines: tuple[str, ...] = ()
    context_config: dict[str, Any] = field(default_factory=dict)
    tool_config: dict[str, Any] = field(default_factory=dict)
    plugin_config: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """把外部传入的列表/字典收敛成独立副本。"""
        for name in ("goals", "secrets", "fallback_lines"):
            object.__setattr__(self, name, tuple(getattr(self, name)))
        for name in ("data", "context_config", "tool_config", "plugin_config"):
            object.__setattr__(self, name, dict(getattr(self, name)))


@dataclass(frozen=True)
class RoleView:
    """角色跨层只读快照；由 `Role.view()` 生成。

    视图是投影，不是状态仓库；外部不能通过它修改历史、卡片或运行时状态。
    全量历史通过 RoleManager 的显式历史查询获取。
    """

    card: RoleCard
    turn_count: int

    @property
    def role_id(self) -> str:
        """角色标识；等价于 `card.id`。"""
        return self.card.id


@dataclass(frozen=True)
class RoleHookContext:
    """角色钩子的回合身份：角色、令牌与意图，供并发插件按回合维护状态。"""

    role_id: str
    token: TurnToken
    intent_kind: str

    @property
    def turn_id(self) -> str:
        """当前回合标识。"""
        return self.token.turn_id


@dataclass(frozen=True)
class ToolPolicy:
    """角色能调用的工具白名单与内循环约束；默认一个都不允许。"""

    allowed: frozenset[str] | None = frozenset()
    max_rounds: int = 3
    timeout_seconds: float = 10.0

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "ToolPolicy":
        """从 JSON 配置解析白名单、内循环轮数与超时。"""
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
        """判断工具是否在白名单内；None 表示全部允许。"""
        return self.allowed is None or name in self.allowed


@dataclass(frozen=True)
class ContextPolicy:
    """一个角色组装上下文时的通用裁剪与来源选择。

    通用排序与裁剪由核心处理；来源专属参数放进 options。
    """

    max_prompt_chars: int | None = None
    allowed_sources: tuple[str, ...] | None = None
    options: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "ContextPolicy":
        """从 JSON 配置解析通用裁剪、来源白名单与开放选项。"""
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
            max_prompt_chars=(
                max(0, int(max_chars)) if max_chars is not None else None
            ),
            allowed_sources=sources,
            options={
                key: value
                for key, value in data.items()
                if key not in {"max_prompt_chars", "allowed_sources"}
            },
        )


@dataclass
class AgentTurnOutcome:
    """RoleAgent 的产物；提交与交付由 RoleRuntime/OutputGateway 完成。"""

    response: RoleResponse
    blocks: list[ContextBlock]
    spoke: bool = True
    metrics: dict = field(default_factory=dict)
    side_effects: list[ToolCall] = field(default_factory=list)


class ContextContributor(Protocol):
    """一个上下文来源。按 StabilityTier 排序，越稳定越靠前。"""

    source: str
    tier: StabilityTier

    def render(
        self,
        role: "ContextRolePort",
        intent_kind: str,
        trigger: dict[str, Any],
        game_view: dict[str, Any] | None,
    ) -> list[Message]:
        """返回本来源生成的消息；无内容时返回空列表。"""
        ...


@dataclass(frozen=True)
class ToolCallContext:
    """`before_tool_call` 闸门载荷。"""

    role_id: str
    call: ToolCall


@dataclass(frozen=True)
class ToolExchange:
    """`after_tool_call` 转换钩子的载荷：角色、调用与结果。"""

    role_id: str
    call: ToolCall
    result: ToolResult