"""表层插件（第二层）的载荷与相位定义。

只放 plugins 层注册点签名里出现的类型；PluginHost/PluginAPI/GateChain 等
行为代码留在各自模块。角色钩子的载荷在 role/types.py，接口层在
interfaces/types.py。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from npc_agent.shared.inputs import PerceivedEvent


class StepPhase:
    """固定相位名；runtime 驱动，插件只读。"""

    INGRESS = "ingress"
    PLAN = "plan"
    ADMISSION = "admission"
    EXECUTION = "execution"
    COMMIT = "commit"
    PROPAGATION = "propagation"
    OUTPUT = "output"
    SETTLE = "settle"


@dataclass(frozen=True)
class ActivationContext:
    role_id: str
    event: PerceivedEvent
    role: Any


@dataclass(frozen=True)
class InitiateContext:
    role_id: str
    goal: str


@dataclass(frozen=True)
class DeliveryResult:
    keep: bool = True
    activate: bool = False
    applied: tuple = ()


class PluginRoleView(Protocol):
    """表层插件可见的角色视图表面；结构匹配 role.view.RoleView。"""

    card: Any
    last_active_at: float | None
