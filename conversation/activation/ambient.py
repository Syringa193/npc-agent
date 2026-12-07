"""默认环境激活策略：显著度阈值、提交冷却与 urgent 必排队。

策略只依据触发载荷和角色开放配置决定激活；冷却状态属于本策略自己的构造
实例，由安装方在 HistoryCommitted / RoleClosed 上维护。显著度只在策略内部
参与阈值判断，对外仍返回 activate 与固定强度。
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any

from conversation.types import (
    Activation,
    ActivationContext,
    ActivationDecision,
    ActivationStrategy,
    ActivationStrength,
    Effect,
)


@dataclass(frozen=True)
class ActivationSettings:
    """默认环境激活参数：显著度阈值与提交冷却。"""

    threshold: float = 0.6
    cooldown_seconds: float = 15.0

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "ActivationSettings":
        """从角色卡配置构造参数，非法数值回退默认并限制到有效范围。"""
        data = data if isinstance(data, dict) else {}
        threshold = _finite_number(data.get("threshold"), 0.6)
        cooldown = _finite_number(data.get("cooldown_seconds"), 15.0)
        return cls(
            threshold=max(0.0, min(1.0, threshold)),
            cooldown_seconds=max(0.0, cooldown),
        )


def _finite_number(value: Any, default: float) -> float:
    """把配置数值转换为有限浮点数；布尔与非法值使用默认值。"""
    if isinstance(value, bool):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


class _ActivationTracker:
    """每个角色上次提交回合的时间；冷却判断用。"""

    def __init__(self) -> None:
        """创建空的活跃时间表。"""
        self._last_active: dict[str, float] = {}

    def mark(self, role_id: str, now: float | None = None) -> None:
        """记录角色上一次提交回合的单调时钟时间。"""
        self._last_active[role_id] = time.monotonic() if now is None else now

    def last_active(self, role_id: str) -> float | None:
        """返回上次活跃时间；从未活跃则为 None。"""
        return self._last_active.get(role_id)

    def forget(self, role_id: str) -> None:
        """角色关闭后丢弃其冷却状态。"""
        self._last_active.pop(role_id, None)


def _is_urgent(effect: Effect) -> bool:
    """仅显式布尔 True 视为紧急，避免字符串 `false` 意外强制排队。"""
    return effect.meta.get("urgent") is True or effect.data.get("urgent") is True


def ambient_activation(
    tracker: _ActivationTracker | None = None,
) -> ActivationStrategy:
    """构造默认环境激活策略；冷却状态只属于本次构造实例。"""
    tracker = tracker or _ActivationTracker()

    async def evaluate(context: ActivationContext) -> ActivationDecision:
        """按显著度、冷却与 urgent 判断是否开工。"""
        trigger = context.trigger
        if trigger.source_id == context.role_id:
            return ActivationDecision(False, reason="self_source")
        if trigger.activation is Activation.NEVER:
            return ActivationDecision(False, reason="activation_never")
        if _is_urgent(trigger):
            return ActivationDecision(
                True, strength=ActivationStrength.QUEUED, reason="urgent"
            )
        plugin_config = context.role.configs.get("plugin", {})
        config = (
            plugin_config.get("activation")
            if isinstance(plugin_config, dict)
            else None
        )
        settings = ActivationSettings.from_dict(config)
        if "salience" not in trigger.data:
            return ActivationDecision(True, reason="no_salience")
        raw_salience = trigger.data.get("salience")
        if isinstance(raw_salience, bool):
            return ActivationDecision(False, reason="invalid_salience")
        try:
            salience = float(raw_salience)
        except (TypeError, ValueError):
            return ActivationDecision(False, reason="invalid_salience")
        if not math.isfinite(salience):
            return ActivationDecision(False, reason="invalid_salience")
        if salience < settings.threshold:
            return ActivationDecision(False, reason="below_threshold")
        last_active = tracker.last_active(context.role_id)
        if (
            not context.recheck
            and settings.cooldown_seconds > 0
            and last_active is not None
        ):
            if time.monotonic() - last_active < settings.cooldown_seconds:
                return ActivationDecision(False, reason="cooldown")
        return ActivationDecision(True, reason="ambient")

    return evaluate


__all__ = ["ActivationSettings", "ambient_activation"]
