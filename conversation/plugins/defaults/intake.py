"""基础接收插件：激活裁决 + 忙时顶替策略。

本插件覆盖旧 inbox / urgency / when_busy 的常见行为，用两道接缝组合实现：
- 激活裁决（S1）：直接对话/紧急触发放行；环境信息（无显著度或低于阈值、
  冷却中）不激活——观察已由 perceive handler 写入历史，静默积累不打断。
- 忙时策略（S10）：紧急触发 replace（顶替）；非紧急激活 defer（核心不动
  当前工作，本插件缓冲触发，待当前回合提交后经 activate effect 重提交）。
  activate 不重复记录观察，信息因已在历史而自动合并（软 steer）。

参数从角色卡 plugin_config["intake"] 读取，核心不解释。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from conversation.types import ActivationContext, ReplaceContext
from conversation.types import Effect
from conversation.types import REPLY
from conversation.turn_events import HistoryCommitted


class ActivationTracker:
    """每个角色上次提交回合的时间；冷却判断用。"""

    def __init__(self) -> None:
        """创建空的活跃时间表。"""
        self._last_active: dict[str, float] = {}

    def mark(self, role_id: str, now: float | None = None) -> None:
        """记录角色上一次提交回合的时间。"""
        self._last_active[role_id] = time.time() if now is None else now

    def last_active(self, role_id: str) -> float | None:
        """返回上次活跃时间；从未活跃则为 None。"""
        return self._last_active.get(role_id)


@dataclass(frozen=True)
class IntakePolicy:
    """默认接收参数：显著度阈值 + 冷却。"""

    threshold: float = 0.6
    cooldown_seconds: float = 15.0

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "IntakePolicy":
        """从角色卡配置构造参数，数值做范围兜底。"""
        data = data or {}
        return cls(
            threshold=max(0.0, min(1.0, float(data.get("threshold", 0.6)))),
            cooldown_seconds=max(
                0.0, float(data.get("cooldown_seconds", 15.0))
            ),
        )


def _is_urgent(effect: Effect) -> bool:
    """回复意图或显式 urgent 标记视为紧急，可以打断在途工作。"""
    return (
        effect.intent == REPLY
        or bool(effect.meta.get("urgent"))
        or bool(effect.data.get("urgent"))
    )


def install_intake(api: Any) -> None:
    """安装接收闸门与忙时策略；延迟触发在提交后重提交。"""
    tracker = ActivationTracker()
    deferred: dict[str, Effect] = {}

    def remember(event: HistoryCommitted) -> None:
        """记录提交时间，作为冷却依据。"""
        tracker.mark(event.role_id)

    def release(event: HistoryCommitted) -> None:
        """当前回合提交后，把该角色被缓冲的激活意图重提交。"""
        trigger = deferred.pop(event.role_id, None)
        if trigger is None:
            return
        resubmitted = Effect(
            source_id="intake",
            target_id=event.role_id,
            kind="activate",
            data=dict(trigger.data),
            intent=trigger.intent,
            meta={
                **trigger.meta,
                "resubmitted": True,
                "origin_kind": trigger.kind,
            },
        )
        api.deliver_effect_later(resubmitted)

    api.on_event(HistoryCommitted, remember)
    api.on_event(HistoryCommitted, release)

    async def gate(context: ActivationContext) -> bool:
        """激活裁决：直接/紧急放行；环境信息按显著度与冷却过滤。"""
        trigger = context.trigger
        if trigger.source_id == context.role_id:
            return False
        if trigger.activate is False:
            return False
        if _is_urgent(trigger):
            return True
        config = context.role.card.plugin_config.get("intake")
        policy = IntakePolicy.from_dict(config)
        salience = trigger.data.get("salience")
        if salience is None:
            return True  # 无显著度的环境事件不参与粗筛，交给忙时策略缓冲
        if float(salience) < policy.threshold:
            return False
        last_active = tracker.last_active(context.role_id)
        if policy.cooldown_seconds > 0 and last_active is not None:
            if time.time() - last_active < policy.cooldown_seconds:
                return False
        return True

    async def replace(context: ReplaceContext) -> str:
        """忙时策略：紧急 replace；其余 defer 并在提交后重提交。"""
        if context.trigger.meta.get("resubmitted"):
            return "replace"
        if _is_urgent(context.trigger):
            return "replace"
        deferred[context.role_id] = context.trigger
        return "defer"

    api.register_activation_policy(gate)
    api.register_replace_policy(replace)
