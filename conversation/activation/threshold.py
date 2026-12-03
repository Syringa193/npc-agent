"""阈值激活策略：把多条评分规则汇总成固定激活结论。

评分规则只提供数值与可选原因，本模块负责求和、阈值映射与最终原因；分数
不会进入 runtime 或插件 API，外部看到的仍是 activate/replace 两个布尔。
"""

from __future__ import annotations

import inspect
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from conversation.types import (
    ActivationContext,
    ActivationDecision,
    ActivationStrategy,
)


@dataclass(frozen=True)
class ActivationScore:
    """一条评分规则的贡献值；只在阈值策略内部使用。"""

    value: float
    reason: str = ""

    def __post_init__(self) -> None:
        """校验分值有限且原因类型合法。"""
        if isinstance(self.value, bool) or not isinstance(
            self.value, (int, float)
        ):
            raise TypeError("ActivationScore.value 必须是数字")
        value = float(self.value)
        if not math.isfinite(value):
            raise ValueError("ActivationScore.value 必须是有限数字")
        object.__setattr__(self, "value", value)
        if not isinstance(self.reason, str):
            raise TypeError("ActivationScore.reason 必须是字符串")


ScoreRule = Callable[
    [ActivationContext],
    ActivationScore | float | int | Awaitable[ActivationScore | float | int],
]


def _finite_value(name: str, value: object) -> float:
    """校验阈值或分值是非布尔有限数字。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} 必须是数字")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name} 必须是有限数字")
    return number


def _normalize_score(result: object) -> ActivationScore:
    """把评分规则返回值归一为 ActivationScore。"""
    if isinstance(result, ActivationScore):
        return result
    if isinstance(result, bool) or not isinstance(result, (int, float)):
        raise TypeError("评分规则必须返回 ActivationScore 或有限数字")
    return ActivationScore(float(result))


def _threshold_reason(
    verdict: str,
    total: float,
    threshold: float,
    details: str,
) -> str:
    """生成阈值裁决的可观测原因。"""
    text = f"{verdict}: score={total:g} threshold={threshold:g}"
    return f"{text}; {details}" if details else text


def threshold_activation(
    *rules: ScoreRule,
    activate_threshold: float = 0.6,
    replace_threshold: float | None = None,
) -> ActivationStrategy:
    """构造阈值策略：分数决定是否激活，达到更高阈值时直接顶替。

    所有规则分值直接求和；规则可通过 ActivationScore.reason 提供原因。
    activate_threshold 是激活线，replace_threshold 是可选的忙时顶替线，必须
    不低于激活线。最终仍返回 ActivationDecision，不暴露分数。
    """
    activate_threshold = _finite_value("activate_threshold", activate_threshold)
    if replace_threshold is not None:
        replace_threshold = _finite_value(
            "replace_threshold", replace_threshold
        )
        if replace_threshold < activate_threshold:
            raise ValueError("replace_threshold 不能低于 activate_threshold")

    async def evaluate(context: ActivationContext) -> ActivationDecision:
        """汇总规则分值并映射为固定激活结论。"""
        total = 0.0
        reasons: list[str] = []
        for rule in rules:
            result = rule(context)
            if inspect.isawaitable(result):
                result = await result
            score = _normalize_score(result)
            total += score.value
            if score.reason:
                reasons.append(score.reason)
        details = "; ".join(reasons)
        if total < activate_threshold:
            return ActivationDecision(
                False,
                reason=_threshold_reason(
                    "below", total, activate_threshold, details
                ),
            )
        if replace_threshold is not None and total >= replace_threshold:
            return ActivationDecision(
                True,
                replace=True,
                reason=_threshold_reason(
                    "replace", total, replace_threshold, details
                ),
            )
        return ActivationDecision(
            True,
            reason=_threshold_reason(
                "activate", total, activate_threshold, details
            ),
        )

    return evaluate


__all__ = ["ActivationScore", "ScoreRule", "threshold_activation"]
