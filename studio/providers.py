"""Studio 的 provider 构造：离线演示、固定脚本与环境变量真实模型。"""

from __future__ import annotations

import json
import os
from dataclasses import replace
from typing import Any

from conversation.role.protocols import ProviderProtocol
from conversation.role.provider.retry import RetryingProvider
from conversation.role.types import LLMRequest, LLMResponse
from studio.project import ProviderSpec


class StudioMockProvider:
    """Studio 演示用离线 provider；规则只服务工作台试玩。"""

    _TOOL_HINTS = ("看看", "查看", "周围", "观察", "look")

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """按最后一条输入生成合法 JSON；工具结果直接转成文本。"""
        messages = request.messages
        if any(m.content.startswith("[工具结果") for m in messages):
            return self._envelope("（看了看）没什么异常。", request)
        last = messages[-1] if messages else None
        last_user = next(
            (m.content for m in reversed(messages) if m.role == "user"), ""
        )
        prompt = last_user or (
            last.content
            if last is not None and "[本轮触发]" in last.content
            else ""
        )
        if any(hint in prompt.lower() for hint in self._TOOL_HINTS):
            return LLMResponse(
                text=json.dumps(
                    {
                        "say": None,
                        "actions": [],
                        "tools": [{"name": "look", "arguments": {}}],
                    },
                    ensure_ascii=False,
                ),
                model="studio-mock",
            )
        if "?" in prompt or "？" in prompt:
            say = "这件事我还需要再想想。"
        elif prompt:
            say = "嗯，我听见了。"
        else:
            say = "（沉默）"
        return self._envelope(say, request)

    @staticmethod
    def _envelope(say: str, request: LLMRequest) -> LLMResponse:
        """生成纯文本响应信封，并附带可演示的估算 usage。"""
        prompt_tokens = max(
            1,
            sum(len(message.content) for message in request.messages) // 4,
        )
        completion_tokens = max(1, len(say) // 4)
        return LLMResponse(
            text=json.dumps({"say": say, "actions": []}, ensure_ascii=False),
            model="studio-mock",
            usage={
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        )


class SpeechOnlyProvider:
    """把任意 provider 响应收敛为纯文本信封。"""

    def __init__(self, inner: ProviderProtocol) -> None:
        """保存被包装的 provider。"""
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        """透传观测属性，例如脚本 provider 的请求记录。"""
        return getattr(self._inner, name)

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """调用内层 provider 并移除动作、效果与工具。"""
        response = await self._inner.complete(request)
        say: str | None
        used_tools = bool(response.tool_calls)
        try:
            payload = json.loads(response.text)
        except (json.JSONDecodeError, TypeError):
            say = response.text.strip() or None
        else:
            raw = payload.get("say") if isinstance(payload, dict) else None
            say = raw if isinstance(raw, str) or raw is None else str(raw)
            used_tools = used_tools or bool(
                payload.get("tools") if isinstance(payload, dict) else None
            )
        if say is None and used_tools:
            say = "我暂时没有更多信息。"
        envelope = json.dumps(
            {"say": say, "actions": [], "effects": [], "tools": []},
            ensure_ascii=False,
        )
        return LLMResponse(
            text=envelope,
            model=response.model,
            usage=dict(response.usage),
        )


class ScriptedProvider:
    """按顺序返回固定台词的离线 provider，并保留请求供断言。"""

    def __init__(self, responses: tuple[str, ...]) -> None:
        """保存脚本并初始化轮转位置。"""
        self._responses = responses
        self._index = 0
        self.requests: list[LLMRequest] = []

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """记录请求并返回下一条脚本响应。"""
        self.requests.append(request)
        response = self._responses[self._index % len(self._responses)]
        self._index += 1
        stripped = response.strip()
        text = (
            stripped
            if stripped.startswith("{")
            else json.dumps(
                {"say": response, "actions": [], "effects": [], "tools": []},
                ensure_ascii=False,
            )
        )
        return LLMResponse(text=text, model="studio-scripted")


class ConfiguredProvider:
    """用 Studio 项目配置覆盖单次请求的模型与温度默认值。"""

    def __init__(self, inner: ProviderProtocol, *, model: str, temperature: float) -> None:
        """保存内层 provider 与项目配置。"""
        self._inner = inner
        self._model = model
        self._temperature = temperature

    def __getattr__(self, name: str) -> Any:
        """透传观测属性与可选生命周期方法。"""
        return getattr(self._inner, name)

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """应用项目模型与温度后调用内层 provider。"""
        request = replace(
            request,
            model=self._model or request.model,
            temperature=self._temperature,
        )
        return await self._inner.complete(request)


def build_usage_pricer(pricing: dict[str, dict[str, float]]):
    """把 Studio 项目价格表转换为 runtime 的 usage 计费函数。

    价格表键是模型名或 `default`/`*`；未命中模型时返回 0。OpenAI 风格的
    prompt_tokens 包含缓存读取，需要先扣除缓存命中再按输入价计费。
    """
    if not pricing:
        return None
    default = dict(pricing.get("default") or pricing.get("*") or {})

    def price(model: str, usage: dict[str, Any]) -> float:
        """按每百万 token 价格换算一次请求成本。"""
        table = pricing.get(model) or default
        if not table:
            return 0.0
        prompt = float(
            usage.get("prompt_tokens", usage.get("input_tokens", 0)) or 0
        )
        completion = float(
            usage.get(
                "completion_tokens", usage.get("output_tokens", 0)
            )
            or 0
        )
        cache_read = float(
            usage.get(
                "cache_read_input_tokens",
                usage.get("cache_read_tokens", 0),
            )
            or 0
        )
        cache_write = float(
            usage.get(
                "cache_creation_input_tokens",
                usage.get("cache_write_tokens", 0),
            )
            or 0
        )
        uncached = (
            max(0.0, prompt - cache_read)
            if "prompt_tokens" in usage
            else prompt
        )
        total = (
            uncached * float(table.get("input_per_million", 0.0))
            + completion * float(table.get("output_per_million", 0.0))
            + cache_read * float(table.get("cache_read_per_million", 0.0))
            + cache_write * float(table.get("cache_write_per_million", 0.0))
        )
        return round(max(0.0, total) / 1_000_000, 8)

    return price


def build_provider(spec: ProviderSpec, *, speech_only: bool = False) -> ProviderProtocol:
    """按项目配置构造 provider；真实密钥只从环境变量读取。"""
    if spec.kind == "mock":
        provider: ProviderProtocol = StudioMockProvider()
    elif spec.kind == "scripted":
        provider = ScriptedProvider(spec.responses)
    elif spec.kind == "openai":
        base_url = os.environ.get("NPC_LLM_BASE_URL")
        api_key = os.environ.get("NPC_LLM_API_KEY")
        model = os.environ.get("NPC_LLM_MODEL")
        if not (base_url and api_key and model):
            raise ValueError(
                "openai provider 需要环境变量 "
                "NPC_LLM_BASE_URL / NPC_LLM_API_KEY / NPC_LLM_MODEL"
            )
        from conversation.role.provider.openai import OpenAICompatProvider

        try:
            inner = OpenAICompatProvider(
                base_url=base_url,
                api_key=api_key,
                model=model,
                json_mode=True,
                modalities=spec.modalities or None,
                context_window=spec.context_window,
            )
        except ImportError as exc:
            raise ValueError(
                "openai provider 需要可选依赖；请安装 npc-agent[llm]"
            ) from exc
        provider = ConfiguredProvider(
            RetryingProvider(inner),
            model=spec.model if spec.model != "mock" else "",
            temperature=spec.temperature,
        )
    else:
        raise ValueError(f"未知 provider: {spec.kind}")
    return SpeechOnlyProvider(provider) if speech_only else provider
