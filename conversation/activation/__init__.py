"""激活包：角色绑定、聚合链、默认环境策略、阈值策略与安装入口。

ActivationDecision / ActivationStrategy 是跨层合同；本包提供角色绑定、聚合链、
默认环境策略、阈值组合器与可替换安装入口，外部策略通过
install_activation(api, strategy=...) 设置默认策略，或通过
PluginAPI.set_role_activation_strategy 绑定单个角色。
"""

from conversation.types import ActivationDecision, ActivationStrategy

from .ambient import ActivationSettings, ambient_activation
from .binding import ActivationBindings, RoleActivation
from .install import install_activation
from .threshold import ActivationScore, ScoreRule, threshold_activation

__all__ = [
    "ActivationBindings",
    "ActivationDecision",
    "ActivationScore",
    "ActivationSettings",
    "ActivationStrategy",
    "RoleActivation",
    "ScoreRule",
    "ambient_activation",
    "install_activation",
    "threshold_activation",
]
