"""参考激活策略插件：显著度阈值 + 冷却的 before_activate 闸门。

核心不做“要不要开口”的判断；本插件是一种可选实现。激活参数从角色卡的
plugin_config["activation"] 读取（核心不解释），开发者可替换成自己的规则
闸门或判断器插件（plugins/reference/decision.py）。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from npc_agent.conversation.plugins.types import (
    ActivationContext,
    PluginRoleView,
)
from npc_agent.shared.inputs import PerceivedEvent

if TYPE_CHECKING:
    from npc_agent.conversation.plugins.api import PluginAPI


@dataclass(frozen=True)
class ActivationPolicy:
    """参考激活参数：显著度阈值 + 冷却。"""

    threshold: float = 0.6
    cooldown_seconds: float = 15.0

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "ActivationPolicy":
        data = data or {}
        return cls(
            threshold=max(0.0, min(1.0, float(data.get("threshold", 0.6)))),
            cooldown_seconds=max(0.0, float(data.get("cooldown_seconds", 15.0))),
        )

    def admits(
        self, view: PluginRoleView, event: PerceivedEvent, now: float | None = None
    ) -> tuple[bool, str]:
        if event.source_id == view.card.id:
            return False, "self_event"
        if event.salience is None or event.salience < self.threshold:
            return False, "below_threshold"
        if self.cooldown_seconds > 0 and view.last_active_at is not None:
            now = time.time() if now is None else now
            if now - view.last_active_at < self.cooldown_seconds:
                return False, "cooldown"
        return True, "salient_event"


def install_activation_gate(api: "PluginAPI") -> None:
    async def gate(context: ActivationContext) -> bool:
        config = context.role.card.plugin_config.get("activation")
        policy = ActivationPolicy.from_dict(config)
        admitted, _ = policy.admits(context.role.view(), context.event)
        return admitted

    api.register_activation_policy(gate)