"""OpenAI 兼容接口：覆盖绝大多数云端厂商（OpenAI/DeepSeek/通义/Kimi/智谱…）
和本地推理服务（Ollama / vLLM / llama.cpp server）。

仅在构造时导入 openai SDK，mock 路径不产生任何第三方依赖。
本地 qwen 示例（Ollama）：base_url=http://localhost:11434/v1, api_key=ollama, model=qwen3:4b
"""

import json
import logging

from conversation.types import LLMRequest, LLMResponse, Message
from conversation.types import ToolCall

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
        except Exception as e:
            # 已知环境问题：NO_PROXY 含 [::1] 等 IPv6 写法时 httpx 解析失败。
            # 兜底：忽略环境代理重试。若你依赖代理访问云端，请修正 NO_PROXY 环境变量。
            log.warning("OpenAI 客户端构造失败（%s），改用忽略环境代理的客户端重试", e)
            self._client = AsyncOpenAI(
                base_url=base_url,
                api_key=api_key,
                http_client=DefaultAsyncHttpxClient(trust_env=False),
            )
        self._model = model
        # 部分本地服务不支持 response_format，默认关闭，靠提示词 + 解析降级兜底
        self._json_mode = json_mode

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """调用 chat completions 并转换回内部响应。"""
        kwargs = {}
        # 原生工具调用与 json_mode 互斥：有 tools 时靠工具 schema 约束输出
        if self._json_mode and not request.tools:
            kwargs["response_format"] = {"type": "json_object"}
        if request.tools:
            kwargs["tools"] = request.tools
        resp = await self._client.chat.completions.create(
            model=self._model,
            messages=[self._to_wire(m) for m in request.messages],
            temperature=request.temperature,
            **kwargs,
        )
        usage = resp.usage.model_dump() if resp.usage else {}
        message = resp.choices[0].message
        return LLMResponse(
            text=message.content or "",
            model=resp.model or self._model,
            usage=usage,
            tool_calls=self._parse_tool_calls(message),
        )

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
    def _parse_tool_calls(message) -> list[ToolCall]:
        """从响应消息中解析原生工具调用。"""
        calls: list[ToolCall] = []
        for tc in getattr(message, "tool_calls", None) or []:
            try:
                args = json.loads(tc.function.arguments or "{}")
            except (json.JSONDecodeError, TypeError):
                args = {}
            calls.append(
                ToolCall(
                    call_id=tc.id,
                    name=tc.function.name,
                    arguments=args if isinstance(args, dict) else {},
                )
            )
        return calls
