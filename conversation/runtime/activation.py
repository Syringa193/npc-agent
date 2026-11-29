"""激活策略：默认接收裁决与可选判断器闸门。

核心不做“要不要开口”的判断；本模块提供两类可注册策略：
- 默认接收：统一激活裁决（S1）+ 忙时准入（S10），参数从角色卡
  plugin_config["activation"] 读取；
- decision：判断器契约与 install_decision_gate，把 DecisionProvider 接成
  AUTO 激活的同一个策略链；场景专用判断应另行注册自己的策略。

不安装时核心默认放行 AUTO 激活；判断器失败按默认值处理。
"""

from __future__ import annotations

import json
import logging
import math
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from conversation.role.types import LLMRequest, Message
from conversation.types import Activation, ActivationContext, BusyContext, Effect
from conversation.turn_events import HistoryCommitted, RoleClosed

log = logging.getLogger(__name__)


# -- 默认接收策略 ----------------------------------------------------------


class ActivationTracker:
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
        """角色关闭后丢弃其冷却状态，避免长驻进程累积与重开角色串味。"""
        self._last_active.pop(role_id, None)


@dataclass(frozen=True)
class ActivationPolicy:
    """默认接收参数：显著度阈值 + 冷却。"""

    threshold: float = 0.6
    cooldown_seconds: float = 15.0

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "ActivationPolicy":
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


def _is_urgent(effect: Effect) -> bool:
    """仅显式布尔 True 视为紧急，避免字符串 `false` 意外强制顶替。"""
    return effect.meta.get("urgent") is True or effect.data.get("urgent") is True


def install_activation(api: Any) -> None:
    """安装接收闸门与忙时策略；pending 由准入账本统一结算。

    回复/显式 urgent 直接 FORCE；环境事件按 salience 阈值与提交冷却过滤。没有
    salience 的环境事件不做粗筛而交给忙时 defer，避免未知语义被默认误判。
    """
    tracker = ActivationTracker()

    def remember(event: HistoryCommitted) -> None:
        """记录提交时间，作为冷却依据。"""
        tracker.mark(event.role_id)

    def forget(event: RoleClosed) -> None:
        """角色关闭后清理冷却状态。"""
        tracker.forget(event.role_id)

    api.on_event(HistoryCommitted, remember)
    api.on_event(RoleClosed, forget)

    async def gate(context: ActivationContext) -> Activation:
        """激活裁决：直接/紧急 FORCE；环境信息按显著度与冷却过滤。"""
        trigger = context.trigger
        if trigger.source_id == context.role_id:
            return Activation.NEVER
        if trigger.activation is Activation.NEVER:
            return Activation.NEVER
        if _is_urgent(trigger):
            return Activation.FORCE
        config = context.role.card.plugin_config.get("activation")
        policy = ActivationPolicy.from_dict(config)
        if "salience" not in trigger.data:
            return Activation.AUTO  # 无显著度的环境事件不参与粗筛，交给忙时策略缓冲
        raw_salience = trigger.data.get("salience")
        if isinstance(raw_salience, bool):
            return Activation.NEVER
        try:
            salience = float(raw_salience)
        except (TypeError, ValueError):
            return Activation.NEVER
        if not math.isfinite(salience) or salience < policy.threshold:
            return Activation.NEVER
        last_active = tracker.last_active(context.role_id)
        if policy.cooldown_seconds > 0 and last_active is not None:
            if time.monotonic() - last_active < policy.cooldown_seconds:
                return Activation.NEVER
        return Activation.AUTO

    async def busy(context: BusyContext) -> str:
        """忙时策略：AUTO 触发一律 defer；FORCE 已在核心跳过本策略。"""
        return "defer"

    api.register_activation_policy(gate)
    api.register_busy_policy(busy)


# -- 判断器（decision） ----------------------------------------------------


@dataclass(frozen=True)
class Decision:
    """一次是/否判断的结果。"""

    yes: bool
    probability: float = 1.0
    reason: str = ""


@dataclass(frozen=True)
class Choice:
    """一次多选判断的结果。"""

    index: int
    option: str
    probability: float = 1.0
    reason: str = ""


class DecisionProvider(Protocol):
    """判断器协议：是/否与多选。"""

    async def yes_no(
        self, question: str, *, context: str = "", default: bool = True
    ) -> Decision:
        """回答一个是/否问题。"""
        ...

    async def choose(
        self,
        options: Sequence[str],
        question: str,
        *,
        context: str = "",
        default: int = 0,
    ) -> Choice:
        """从选项中选择一个。"""
        ...


class ScriptedDecisionProvider:
    """离线判断替身：按预设序列返回，用尽后回到 default。测试/回放用。"""

    def __init__(
        self,
        decisions: list[Decision] | None = None,
        choices: list[Choice] | None = None,
    ) -> None:
        """复制预设序列并初始化调用计数。"""
        self._decisions = list(decisions or [])
        self._choices = list(choices or [])
        self.calls = 0

    async def yes_no(
        self, question: str, *, context: str = "", default: bool = True
    ) -> Decision:
        """按序列返回预设判断，用尽后返回默认值。"""
        self.calls += 1
        if self._decisions:
            return self._decisions.pop(0)
        return Decision(default, 1.0, "scripted_default")

    async def choose(
        self,
        options: Sequence[str],
        question: str,
        *,
        context: str = "",
        default: int = 0,
    ) -> Choice:
        """按序列返回预设选择，用尽后返回默认选项。"""
        self.calls += 1
        if self._choices:
            return self._choices.pop(0)
        idx = max(0, min(default, len(options) - 1))
        return Choice(idx, options[idx], 1.0, "scripted_default")


def _strip_code_fence(raw: str) -> str:
    """剥掉 markdown 代码围栏（本地小模型常把 JSON 包在 ```json ... ``` 里）。"""
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1]
        if text.rstrip().endswith("```"):
            text = text.rstrip()[:-3]
    return text.strip()


class LLMDecisionProvider:
    """用生成模型答枚举契约做判断；置信度只作宿主闸门，不授权工具。"""

    def __init__(
        self,
        provider: Any,  # 任何带 complete(LLMRequest) 的模型适配器，不跨层引用 provider 类型
        *,
        threshold: float = 0.5,
        timeout_seconds: float | None = 10.0,
    ) -> None:
        """保存模型适配器、置信阈值与调用超时。"""
        self._provider = provider
        self._threshold = threshold
        self._timeout = timeout_seconds

    async def _ask(self, system: str, user: str) -> dict | None:
        """请求 JSON 判断；解析失败或调用异常返回 None。"""
        try:
            resp = await self._provider.complete(
                LLMRequest(
                    messages=[Message("system", system), Message("user", user)],
                    temperature=0.0,
                    timeout_seconds=self._timeout,
                )
            )
            data = json.loads(_strip_code_fence(resp.text))
            return data if isinstance(data, dict) else None
        except Exception:
            log.exception("判断调用失败 -> 默认值")
            return None

    async def yes_no(
        self, question: str, *, context: str = "", default: bool = True
    ) -> Decision:
        """让模型回答 yes/no，并按阈值解释置信度。"""
        system = (
            "你是判断器，只输出 JSON：{\"answer\": \"yes\"|\"no\", "
            "\"confidence\": 0.0~1.0}。不要输出其它内容。"
        )
        user = f"{question}\n\n背景：\n{context}" if context else question
        data = await self._ask(system, user)
        if data is None:
            return Decision(default, 0.0, "decision_failed")
        answer = str(data.get("answer", "")).lower()
        conf = max(0.0, min(1.0, _finite_number(data.get("confidence"), 0.0)))
        if answer not in ("yes", "no"):
            return Decision(default, 0.0, "decision_invalid")
        yes = answer == "yes" and conf >= self._threshold
        return Decision(yes, conf, "llm_decision")

    async def choose(
        self,
        options: Sequence[str],
        question: str,
        *,
        context: str = "",
        default: int = 0,
    ) -> Choice:
        """让模型选择选项，非法编号回退到默认项。"""
        idx_default = max(0, min(default, len(options) - 1))
        if not options:
            return Choice(0, "", 0.0, "no_options")
        numbered = "\n".join(f"{i}. {o}" for i, o in enumerate(options))
        system = (
            "你是选择器，只输出 JSON：{\"index\": <整数>, \"confidence\": 0.0~1.0}。"
            "index 是选项编号。不要输出其它内容。"
        )
        user = f"{question}\n\n选项：\n{numbered}"
        if context:
            user += f"\n\n背景：\n{context}"
        data = await self._ask(system, user)
        if data is None:
            return Choice(idx_default, options[idx_default], 0.0, "choice_failed")
        try:
            idx = int(data.get("index", idx_default))
        except (TypeError, ValueError):
            idx = idx_default
        if idx < 0 or idx >= len(options):
            idx = idx_default
        conf = max(0.0, min(1.0, _finite_number(data.get("confidence"), 0.0)))
        return Choice(idx, options[idx], conf, "llm_choice")


def _trigger_text(context: ActivationContext) -> str:
    """把触发 effect 的开放载荷渲染为可读文本。"""
    payload = context.trigger.data
    for key in ("text", "goal"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)


def install_decision_gate(api: Any, provider: Any) -> None:
    """把判断器安装为统一激活链上的一条条件策略。"""

    async def decision_gate(context: ActivationContext) -> Activation:
        """精筛触发；判断器异常按其默认值语义放行。"""
        try:
            decision = await provider.yes_no(
                "这个角色现在应该开口回应吗？",
                context=_trigger_text(context),
                default=True,
            )
            return Activation.AUTO if decision.yes else Activation.NEVER
        except Exception:
            log.exception("判断器异常 -> 按默认值放行")
            return Activation.AUTO

    api.register_activation_policy(decision_gate)


__all__ = [
    "ActivationPolicy",
    "ActivationTracker",
    "Choice",
    "Decision",
    "DecisionProvider",
    "LLMDecisionProvider",
    "ScriptedDecisionProvider",
    "install_activation",
    "install_decision_gate",
]
