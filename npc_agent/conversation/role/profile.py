"""角色档案：把“角色是谁”和“角色怎么行动”组合起来。

card 是内容（JSON，含目标/秘密/插件配置）；context/tools 是角色行为策略；
contributors 是角色额外的上下文来源。队列策略属于调度域，由 runtime 从
card.queue_config 构造，不在档案里。

激活策略（显著度/冷却等）不内置：核心默认放行，由表层插件注册闸门实现，
参数放在 card.plugin_config 里由插件读取。角色之间“谁能影响谁”也不在档案里，
而在对话层的图边与插件权限表中。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from npc_agent.conversation.role.card import RoleCard
from npc_agent.conversation.role.policies import ContextPolicy, ToolPolicy
from npc_agent.shared.start_mode import StartMode

if TYPE_CHECKING:
    from npc_agent.conversation.role.types import ContextContributor


@dataclass
class RoleProfile:
    card: RoleCard
    start_mode: StartMode = StartMode.AUTO
    context: ContextPolicy = field(default_factory=ContextPolicy)
    tools: ToolPolicy = field(default_factory=ToolPolicy)
    contributors: list[ContextContributor] = field(default_factory=list)

    @classmethod
    def from_card(
        cls,
        card: RoleCard,
        *,
        start_mode: StartMode | None = None,
        contributors: list[ContextContributor] | None = None,
    ) -> "RoleProfile":
        """从角色卡 + 行为策略组装档案；content 里的配置在这里变成类型。"""
        return cls(
            card=card,
            start_mode=start_mode or StartMode.AUTO,
            context=ContextPolicy.from_dict(card.context_config),
            tools=ToolPolicy.from_dict(card.tool_config),
            contributors=list(contributors or []),
        )