"""OpenAI 兼容接口：覆盖绝大多数云端厂商（OpenAI/DeepSeek/通义/Kimi/智谱…）
和本地推理服务（Ollama / vLLM / llama.cpp server）。

仅在构造时导入 openai SDK，mock 路径不产生任何第三方依赖。
本地 qwen 示例（Ollama）：base_url=http://localhost:11434/v1, api_key=ollama, model=qwen3:4b
"""

import logging

from npc_agent.shared.messages import LLMRequest, LLMResponse

log = logging.getLogger(__name__)


class OpenAICompatProvider:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        json_mode: bool = False,
    ) -> None:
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
        kwargs = {}
        if self._json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        resp = await self._client.chat.completions.create(
            model=self._model,
            messages=[{"role": m.role, "content": m.content} for m in request.messages],
            temperature=request.temperature,
            **kwargs,
        )
        usage = resp.usage.model_dump() if resp.usage else {}
        return LLMResponse(
            text=resp.choices[0].message.content or "",
            model=resp.model or self._model,
            usage=usage,
        )