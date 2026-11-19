"""表层插件（第二层）：目录在 conversation/plugins，实例由 runtime 持有。

types/host/api/gates/tool_registry/projection 是表层插件基础设施：
- types：本层载荷（StepPhase / ActivationContext / InitiateContext / DeliveryResult）；
- PluginHost：固定相位、默认/覆盖账本、冲突策略、capabilities；
- PluginAPI：route/delivery/activation/scheduler/能力注册点与注销账本；
- gates：GateChain 策略链行为；
- tool_registry：可注册工具网关；
- projection：插件拿到的角色只读投影。

reference/ 是可选的参考插件（activation/audience/decision/group_router/
influence/priority），不属于核心机制。接口插件在 interfaces（Pipeline 管），
角色钩子在 role/hooks（role 域管）；本层不暴露它们，避免跨层引用。
"""

from .api import PluginAPI
from .gates import GateChain
from .host import PluginConflictError, PluginHost
from .projection import ReadOnlyRoleRuntime, ReadOnlyRoleRuntimes, ReadOnlyRole, ReadOnlyRoles
from .tool_registry import ToolRegistry
from .types import ActivationContext, DeliveryResult, InitiateContext, StepPhase

__all__ = [
    "ActivationContext",
    "DeliveryResult",
    "GateChain",
    "InitiateContext",
    "StepPhase",
    "PluginAPI",
    "PluginConflictError",
    "PluginHost",
    "ReadOnlyRoleRuntime",
    "ReadOnlyRoleRuntimes",
    "ReadOnlyRole",
    "ReadOnlyRoles",
    "ToolRegistry",
]
