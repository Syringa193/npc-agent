"""角色档案装配：把角色卡与行为策略组装成 RoleProfile。

card 是内容（JSON，含目标/秘密/插件配置）；ContextPolicy 与 ToolPolicy
分别是 context / agent 子域的策略，由 from_card 从 card 配置解析。

激活策略（显著度/冷却等）不内置：核心默认放行，由表层插件注册闸门实现，
参数放在 card.plugin_config 里由插件读取。角色之间“谁能影响谁”也不在档案里，
而在对话层的图边与插件权限表中。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from conversation.role.types import ContextPolicy, ToolPolicy
from conversation.role.types import RoleCard

if TYPE_CHECKING:
    from conversation.role.types import ContextContributor


@dataclass
class RoleProfile:
    """角色卡与派生行为策略的组装结果。"""

    card: RoleCard
    context: ContextPolicy = field(default_factory=ContextPolicy)
    tools: ToolPolicy = field(default_factory=ToolPolicy)
    contributors: list[ContextContributor] = field(default_factory=list)

    @classmethod
    def from_card(
        cls,
        card: RoleCard,
        *,
        contributors: list[ContextContributor] | None = None,
    ) -> "RoleProfile":
        """从角色卡 + 行为策略组装档案；content 里的配置在这里变成类型。"""
        return cls(
            card=card,
            context=ContextPolicy.from_dict(card.context_config),
            tools=ToolPolicy.from_dict(card.tool_config),
            contributors=list(contributors or []),
        )

    def update_card(self, updates: dict) -> tuple[str, ...]:
        """按白名单更新可变字段并刷新派生策略；返回实际生效字段名。

        身份 id 不可变；未知字段静默忽略。配置字典做浅合并，其余字段整体替换。
        """
        mutable = {
            "name",
            "persona",
            "goals",
            "secrets",
            "fallback_lines",
            "data",
            "context_config",
            "tool_config",
            "plugin_config",
        }
        config_keys = {"data", "context_config", "tool_config", "plugin_config"}
        applied: dict = {}
        for key, value in updates.items():
            if key not in mutable:
                continue
            if key in config_keys and isinstance(value, dict):
                applied[key] = {**getattr(self.card, key), **value}
            else:
                applied[key] = value
        if not applied:
            return ()
        self.card = replace(self.card, **applied)
        if "context_config" in applied:
            self.context = ContextPolicy.from_dict(self.card.context_config)
        if "tool_config" in applied:
            self.tools = ToolPolicy.from_dict(self.card.tool_config)
        return tuple(sorted(applied))
