"""OpenAI 兼容 provider：按需导入 SDK，支持云端与本地推理服务。

内部 Message/ToolCall 与 chat completions wire 格式在这里互转。原生工具参数
必须是对象，缺失 id/name 或非法 JSON 直接拒绝；SDK 异常交给上层重试或降级。
"""

import json
import logging
from typing import Any

from conversation.role.types import LLMRequest, LLMResponse, Message, ToolCall

log = logging.getLogger(__name__)


class OpenAICompatProvider:
    """OpenAI 兼容协议的 provider；只在构造时导入 SDK。"""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        json_mode: bool = False,
    ) -> None:
        """创建客户端；环境代理配置异常时退回忽略代理。"""
        from openai import AsyncOpenAI, DefaultAsyncHttpxClient

        try:
            self._client = AsyncOpenAI(base_url=base_url, api_key=api_key)
        except Exception as exc:
            # NO_PROXY 含 [::1] 等 IPv6 写法时，HTTPX 会抛出 InvalidURL。
            if type(exc).__name__ != "InvalidURL":
                raise
            log.warning("环境代理地址无效（%s），改用忽略环境代理的客户端重试", exc)
            self._client = AsyncOpenAI(
                base_url=base_url,
                api_key=api_key,
                http_client=DefaultAsyncHttpxClient(trust_env=False),
            )
        self._model = model
        # 部分本地服务不支持 response_format，默认关闭，靠提示词 + 解析降级兜底
        self._json_mode = json_mode

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """调用 chat completions，并把 wire 响应转换回内部合同。

        model/messages/tools 等稳定字段由 request 直接提供，data 只扩展未占用
        参数；tools 与 json_mode 互斥。响应如实回传服务端 model、usage 与原生工具调用。
        """
        protected = {
            "model",
            "messages",
            "temperature",
            "tools",
            "max_tokens",
            "timeout",
            "response_format",
        }
        kwargs = {
            key: value
            for key, value in request.data.items()
            if key not in protected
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
        model = request.model or self._model
        resp = await self._client.chat.completions.create(
            model=model,
            messages=[self._to_wire(m) for m in request.messages],
            temperature=request.temperature,
            **kwargs,
        )
        usage = resp.usage.model_dump() if resp.usage else {}
        if not resp.choices:
            raise ValueError("OpenAI 返回空 choices")
        message = resp.choices[0].message
        return LLMResponse(
            text=message.content or "",
            model=resp.model or model,
            usage=usage,
            tool_calls=self._parse_tool_calls(message),
        )

    async def close(self) -> None:
        """关闭底层 HTTP 客户端。"""
        await self._client.close()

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
