"""判断器插件：判断契约 + 把判断接成激活前 / 主动发起前的可选闸门。

核心不做任何“要不要开口”的判断——节点被激活就一定跑 RoleAgent。判断是
开发者可选的 ActivationPolicy。本模块提供：

- 判断契约与实现：DecisionProvider 协议、LLMDecisionProvider（真实模型答
  枚举 JSON）、ScriptedDecisionProvider（离线回放）。判断与生成分离，带
  校准概率 + 阈值 + 失败默认值。
- install_decision_gates：把一个 DecisionProvider 翻译成两个 gate：
    before_activate（环境事件激活前精筛，失败默认放行）；
    before_initiate（主动发起前人格自检，失败默认不发）。

不安装时核心默认放行激活；主动发起只过空的 before_initiate 闸门。判断器
只是 gate 的一种实现，开发者也可注册自己的显著度/冷却/规则策略。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from conversation.types import (
    ActivationContext,
    InitiateContext,
    LLMRequest,
    Message,
)

log = logging.getLogger(__name__)


def strip_code_fence(raw: str) -> str:
    """剥掉 markdown 代码围栏（本地小模型常把 JSON 包在 ```json ... ``` 里）。"""
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1]
        if text.rstrip().endswith("```"):
            text = text.rstrip()[:-3]
    return text.strip()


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
            data = json.loads(strip_code_fence(resp.text))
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
        conf = float(data.get("confidence", 0.0) or 0.0)
        conf = max(0.0, min(1.0, conf))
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
        conf = max(0.0, min(1.0, float(data.get("confidence", 0.0) or 0.0)))
        return Choice(idx, options[idx], conf, "llm_choice")


def _trigger_text(context: ActivationContext) -> str:
    """把触发 effect 的开放载荷渲染为可读文本。"""
    payload = context.trigger.data
    for key in ("text", "goal"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)


def install_decision_gates(api: Any, provider: Any) -> None:
    """把判断器安装为激活前与发起前两道闸门。"""

    async def activate_gate(context: ActivationContext) -> bool:
        """精筛触发；判断失败默认放行。"""
        trigger = _trigger_text(context)
        decision = await provider.yes_no(
            "这个角色现在应该开口回应吗？", context=trigger, default=True
        )
        return decision.yes

    async def initiate_gate(context: InitiateContext) -> bool:
        """自检主动发起是否合适；判断失败默认不发。"""
        decision = await provider.yes_no(
            "以这个角色的身份主动发起这个对话合适吗？",
            context=context.goal,
            default=False,
        )
        return decision.yes

    api.register_activation_policy(activate_gate)
    api.register_initiate_policy(initiate_gate)
