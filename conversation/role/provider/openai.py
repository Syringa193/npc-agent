"""OpenAI 形式 provider：按需导入 SDK，支持云端与本地推理服务。

内部 Message/ToolCall 与 chat completions wire 格式在这里互转。原生工具参数
必须是对象，缺失 id/name 或非法 JSON 直接拒绝；SDK 异常交给上层重试或降级。
`complete` 返回完整响应，`stream` 逐段产出文本并在结束时给出完整响应；
`data` 不能覆盖模型、消息、流式开关等稳定字段。
"""

from __future__ import annotations

import copy
import inspect
import json
import logging
from collections.abc import AsyncIterator, Iterable
from typing import Any

from conversation.role.types import (
    LLMRequest,
    LLMResponse,
    LLMStreamChunk,
    Message,
    ProviderCapabilities,
    ToolCall,
)

log = logging.getLogger(__name__)

_PROTECTED_REQUEST_KEYS = frozenset(
    {
        "model",
        "messages",
        "temperature",
        "tools",
        "max_tokens",
        "timeout",
        "response_format",
        "stream",
        "stream_options",
        "n",
    }
)


class OpenAICompatProvider:
    """OpenAI 形式 provider；只在构造时导入 SDK。"""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        json_mode: bool = False,
        *,
        modalities: Iterable[str] | None = None,
        context_window: int | None = None,
    ) -> None:
        """创建客户端；环境代理配置异常时退回忽略代理。

        默认声明文本与原生工具能力；不支持工具的兼容服务应显式传入
        `modalities={"text"}`，工具历史会在请求前降级。
        """
        from openai import AsyncOpenAI, DefaultAsyncHttpxClient

        try:
            # 重试唯一收口到 RetryingProvider；SDK 隐藏重试会绕过框架分类。
            self._client = AsyncOpenAI(
                base_url=base_url, api_key=api_key, max_retries=0
            )
        except Exception as exc:
            # NO_PROXY 含 [::1] 等 IPv6 写法时，HTTPX 会抛出 InvalidURL。
            if type(exc).__name__ != "InvalidURL":
                raise
            log.warning("环境代理地址无效（%s），改用忽略环境代理的客户端重试", exc)
            self._client = AsyncOpenAI(
                base_url=base_url,
                api_key=api_key,
                max_retries=0,
                http_client=DefaultAsyncHttpxClient(trust_env=False),
            )
        self._model = model
        # 部分本地服务不支持 response_format，默认关闭，靠提示词 + 解析降级兜底
        self._json_mode = json_mode
        self.capabilities = ProviderCapabilities(
            model=model,
            modalities=(
                frozenset(modalities)
                if modalities is not None
                else frozenset({"text", "tool_use"})
            ),
            context_window=context_window,
        )

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """调用 chat completions，并把 wire 响应转换回内部合同。

        model/messages/tools 等稳定字段由 request 直接提供，data 只扩展未占用
        参数；tools 与 json_mode 互斥。响应如实回传服务端 model、usage 与原生工具调用。
        """
        model = request.model or self._model
        resp = await self._client.chat.completions.create(
            model=model,
            messages=[self._to_wire(m) for m in request.messages],
            temperature=request.temperature,
            **self._request_kwargs(request),
        )
        usage = resp.usage.model_dump() if resp.usage else {}
        if not resp.choices:
            raise ValueError("OpenAI 返回空 choices")
        choice = resp.choices[0]
        message = choice.message
        finish_reason = getattr(choice, "finish_reason", None)
        return LLMResponse(
            text=message.content or "",
            model=resp.model or model,
            stop_reason=(
                str(finish_reason)
                if finish_reason is not None
                else ""
            ),
            usage=usage,
            tool_calls=self._parse_tool_calls(message),
            data=(
                {"finish_reason": str(finish_reason)}
                if finish_reason is not None
                else {}
            ),
        )

    async def stream(self, request: LLMRequest) -> AsyncIterator[LLMStreamChunk]:
        """流式调用 chat completions，逐段产出文本并累积完整响应。

        文本增量立即交给上层；工具调用参数可能跨块到达，在这里按 index 拼接，
        流结束后统一解析为完整 LLMResponse。服务端未返回 usage 时保持为空。
        """
        model = request.model or self._model
        response = await self._client.chat.completions.create(
            model=model,
            messages=[self._to_wire(m) for m in request.messages],
            temperature=request.temperature,
            stream=True,
            **self._request_kwargs(request, streaming=True),
        )
        text_parts: list[str] = []
        tool_buffers: dict[int, dict[str, str]] = {}
        response_model = model
        usage: dict[str, Any] = {}
        finish_reason = None
        try:
            async for chunk in response:
                if getattr(chunk, "model", None):
                    response_model = chunk.model
                if getattr(chunk, "usage", None):
                    usage = chunk.usage.model_dump()
                if not chunk.choices:
                    continue
                choice = chunk.choices[0]
                if getattr(choice, "finish_reason", None) is not None:
                    finish_reason = choice.finish_reason
                delta = choice.delta
                content = getattr(delta, "content", None)
                if content:
                    text_parts.append(content)
                    yield LLMStreamChunk(text=content)
                for item in getattr(delta, "tool_calls", None) or []:
                    index = item.index if isinstance(item.index, int) else 0
                    buffer = tool_buffers.setdefault(
                        index, {"id": "", "name": "", "arguments": ""}
                    )
                    if item.id:
                        buffer["id"] = item.id
                    function = getattr(item, "function", None)
                    if function is None:
                        continue
                    if function.name:
                        buffer["name"] += function.name
                    if function.arguments:
                        buffer["arguments"] += function.arguments
        finally:
            close = getattr(response, "close", None)
            if callable(close):
                closed = close()
                if inspect.isawaitable(closed):
                    await closed
        yield LLMStreamChunk(
            response=LLMResponse(
                text="".join(text_parts),
                model=response_model,
                stop_reason=(
                    str(finish_reason)
                    if finish_reason is not None
                    else ""
                ),
                usage=usage,
                tool_calls=self._parse_tool_buffers(tool_buffers),
                data=(
                    {"finish_reason": str(finish_reason)}
                    if finish_reason is not None
                    else {}
                ),
            )
        )

    async def close(self) -> None:
        """关闭底层 HTTP 客户端。"""
        await self._client.close()

    def _request_kwargs(
        self, request: LLMRequest, *, streaming: bool = False
    ) -> dict[str, Any]:
        """把可选参数转换成 chat completions 关键字；稳定字段不被 data 覆盖。"""
        kwargs = {
            key: value
            for key, value in request.data.items()
            if key not in _PROTECTED_REQUEST_KEYS
        }
        # 原生工具调用与 json_mode 互斥：有 tools 时靠工具 schema 约束输出
        if self._json_mode and not request.tools:
            kwargs["response_format"] = {"type": "json_object"}
        if request.tools:
            kwargs["tools"] = request.tools
        if request.max_tokens is not None:
            kwargs["max_tokens"] = request.max_tokens
        if request.timeout_seconds is not None:
            kwargs["timeout"] = request.timeout_seconds
        if streaming:
            options = request.data.get("stream_options")
            kwargs["stream_options"] = (
                copy.deepcopy(options)
                if isinstance(options, dict)
                else {"include_usage": True}
            )
        return kwargs

    @staticmethod
    def _to_wire(m: Message) -> dict:
        """把内部消息转换成 OpenAI wire 格式。"""
        wire: dict = {"role": m.role, "content": m.content}
        if m.tool_calls:
            wire["tool_calls"] = [
                {
                    "id": c.call_id,
                    "type": "function",
                    "function": {
                        "name": c.name,
                        "arguments": json.dumps(c.arguments, ensure_ascii=False),
                    },
                }
                for c in m.tool_calls
            ]
        if m.tool_call_id is not None:
            wire["tool_call_id"] = m.tool_call_id
        return wire

    @staticmethod
    def _parse_tool_buffers(
        buffers: dict[int, dict[str, str]]
    ) -> list[ToolCall]:
        """把流式拼接的原生工具调用转换成内部合同。"""
        calls: list[ToolCall] = []
        seen: set[str] = set()
        for index in sorted(buffers):
            buffer = buffers[index]
            call_id = buffer["id"]
            name = buffer["name"]
            if not call_id or not name:
                raise ValueError("原生工具调用缺少 id 或 name")
            if call_id in seen:
                raise ValueError(f"重复的原生工具调用 id: {call_id}")
            try:
                arguments = json.loads(buffer["arguments"] or "{}")
            except (json.JSONDecodeError, TypeError) as exc:
                raise ValueError(f"工具 {name} 参数不是合法 JSON") from exc
            if not isinstance(arguments, dict):
                raise ValueError(f"工具 {name} 参数必须是对象")
            seen.add(call_id)
            calls.append(
                ToolCall(call_id=call_id, name=name, arguments=arguments)
            )
        return calls

    @staticmethod
    def _parse_tool_calls(message: Any) -> list[ToolCall]:
        """从响应消息中解析原生工具调用。"""
        calls: list[ToolCall] = []
        seen: set[str] = set()
        for tc in getattr(message, "tool_calls", None) or []:
            if not tc.id or not tc.function.name:
                raise ValueError("原生工具调用缺少 id 或 name")
            if tc.id in seen:
                raise ValueError(f"重复的原生工具调用 id: {tc.id}")
            try:
                args = json.loads(tc.function.arguments or "{}")
            except (json.JSONDecodeError, TypeError) as exc:
                raise ValueError(f"工具 {tc.function.name} 参数不是合法 JSON") from exc
            if not isinstance(args, dict):
                raise ValueError(f"工具 {tc.function.name} 参数必须是对象")
            seen.add(tc.id)
            calls.append(
                ToolCall(
                    call_id=tc.id,
                    name=tc.function.name,
                    arguments=args,
                )
            )
        return calls


__all__ = ["OpenAICompatProvider"]
