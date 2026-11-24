"""表层插件（第二层）：目录在 conversation/plugins，实例由 runtime 持有。

host/api/policy_chains/tool_registry/projection 是表层插件基础设施：
- PluginHost：固定相位、注册账本与 capabilities；
- PluginAPI：闸门/顶替/调度/路由/效果/能力注册点与注销账本；
- policy_chains：GateChain / ReplacePolicyChain 策略链行为；
- tool_registry：可注册工具网关；
- projection：插件拿到的角色/运行时只读投影。

接缝载荷（ActivationContext/InitiateContext/ReplaceContext）在 conversation/types.py。
defaults/ 是随框架提供的正交组件（default_actions/card_updates/intake/audience/
edge_permissions/effect_guard/decision/priority/propagation/ordering），不属于核心
机制；外界插件通过 setup(api) 注册，与默认组件区分。接口插件在 interfaces（Pipeline 管），角色钩子在 role/hooks
（role 域管）；需要替换流程的复杂扩展放 conversation/extension/，纯输入侧工具
（组索引等）放 inbound/。
"""

from .api import PluginAPI
from .policy_chains import GateChain, ReplacePolicyChain
from .host import PluginHost
from .projection import (
    ReadOnlyRoleRuntime,
    ReadOnlyRoleRuntimes,
    RoleViews,
)
from .tool_registry import ToolRegistry

__all__ = [
    "GateChain",
    "PluginAPI",
    "PluginHost",
    "ReadOnlyRoleRuntime",
    "ReadOnlyRoleRuntimes",
    "ReplacePolicyChain",
    "RoleViews",
    "ToolRegistry",
]
