"""表层插件基础设施：目录在 conversation/plugins，实例由 runtime 持有。

- PluginHost：固定相位、共享注册表、路由中间件、后台任务与 capabilities；
- PluginAPI：闸门/忙时/调度/路由/效果/能力注册点与注销账本；
- policy_chains：GateChain / BusyPolicyChain / PrecommitChain 策略链行为。

接缝载荷（ActivationContext/InitiateContext/BusyContext）在 conversation/types.py。
角色/运行时只读投影在 runtime/views.py，工具注册表在 conversation/tool_registry.py。
当前项目的默认实现已按功能归位（runtime/graph/scheduler/actions/effects），本包
不再存放 defaults 实例；外界插件通过 setup(api) 注册自己的实现。接口插件在
interfaces（Pipeline 管），角色钩子在 role/hooks（role 域管）；需要替换流程的
复杂扩展放 conversation/extension/，纯输入侧工具（组索引等）放 inbound/。
"""

from .api import PluginAPI
from .host import PluginHost
from .policy_chains import BusyPolicyChain, GateChain, PrecommitChain

__all__ = [
    "BusyPolicyChain",
    "GateChain",
    "PluginAPI",
    "PluginHost",
    "PrecommitChain",
]
