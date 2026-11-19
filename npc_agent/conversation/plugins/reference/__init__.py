"""参考表层插件：可选策略与装配示例，不属于核心机制。

- activation：按角色卡参数做激活粗筛；
- audience：定向发言/私聊；
- decision：判断器闸门（激活前 / 主动发起前）；
- group_router：组/区域扇出；
- influence：角色间权限/传播/内部效果；
- priority：优先级/aging 调度规则。
"""

from .activation import install_activation_gate
from .audience import AudiencePlugin
from .decision import (
    Choice,
    Decision,
    DecisionProvider,
    LLMDecisionProvider,
    ScriptedDecisionProvider,
    install_decision_gates,
)
from .group_router import Group, GroupRouter
from .influence import (
    Channels,
    InfluencePlugin,
    edges_from_permissions,
    permissions_from_cards,
)
from .priority import (
    AgingRule,
    install_aging_ordering,
    install_priority_ordering,
    priority_rule,
)

__all__ = [
    "AgingRule",
    "AudiencePlugin",
    "Channels",
    "Choice",
    "Decision",
    "DecisionProvider",
    "Group",
    "GroupRouter",
    "InfluencePlugin",
    "LLMDecisionProvider",
    "ScriptedDecisionProvider",
    "edges_from_permissions",
    "install_aging_ordering",
    "install_activation_gate",
    "install_decision_gates",
    "install_priority_ordering",
    "permissions_from_cards",
    "priority_rule",
]
