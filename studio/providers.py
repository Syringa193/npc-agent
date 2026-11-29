"""Studio 的 provider 构造：离线 mock、固定脚本与环境变量真实模型。"""

from __future__ import annotations

import json
import os
from dataclasses import replace
from typing import Any

from conversation.role.protocols import LLMProvider
from conversation.role.provider.mock import MockProvider
from conversation.role.types import LLMRequest, LLMResponse
from studio.project import ProviderSpec


class SpeechOnlyProvider:
    """把任意 provider 响应收敛为纯文本信封。"""

    def __init__(self, inner: LLMProvider) -> None:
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
            {"version": 1, "say": say, "actions": [], "effects": [], "tools": []},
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
                {"version": 1, "say": response, "actions": [], "effects": [], "tools": []},
                ensure_ascii=False,
            )
        )
        return LLMResponse(text=text, model="studio-scripted")


class ConfiguredProvider:
    """用 Studio 项目配置覆盖单次请求的模型与温度默认值。"""

    def __init__(self, inner: LLMProvider, *, model: str, temperature: float) -> None:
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


def build_provider(spec: ProviderSpec, *, speech_only: bool = False) -> LLMProvider:
    """按项目配置构造 provider；真实密钥只从环境变量读取。"""
    if spec.kind == "mock":
        provider: LLMProvider = MockProvider()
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
        from conversation.role.provider.openai_compat import OpenAICompatProvider

        provider = ConfiguredProvider(
            OpenAICompatProvider(
                base_url=base_url,
                api_key=api_key,
                model=model,
                json_mode=True,
            ),
            model=spec.model if spec.model != "mock" else "",
            temperature=spec.temperature,
        )
    else:
        raise ValueError(f"未知 provider: {spec.kind}")
    return SpeechOnlyProvider(provider) if speech_only else provider
