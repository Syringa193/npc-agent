"""可选的模型流式调用：消费 provider 增量并投影台词。

本文件是 agent 层唯一知道 `LLMStreamChunk`、增量投影器和 `SayDeltaPort` 的地方；
`agent_loop` 只决定用完整请求还是流式请求，不关心增量如何拼接。每个 step 的
增量都直接流出；该 step 提交后由 Turn 关闭本步流并开启下一步的新流。最终
`LLMResponse` 仍是解析、提交与记录的唯一依据。
"""

from __future__ import annotations

import asyncio
import logging

from conversation.role.protocols import (
    ProviderProtocol,
    ResponseParser,
    SayDeltaPort,
)
from conversation.role.types import LLMRequest, LLMResponse, LLMStreamChunk

log = logging.getLogger(__name__)


class StreamingCompletion:
    """一个 step 内的可选流式模型调用与台词投影。

    provider 实现 `stream` 且解析器提供增量投影时才可用；`run` 返回完整响应，
    已流出的台词通过 `partial_say` 留给中断/降级路径使用。实例按 step 创建，
    跨 step 不复用，避免把上一轮的部分台词带入下一轮。
    """

    def __init__(
        self,
        provider: ProviderProtocol,
        response_parser: ResponseParser,
        say_stream: SayDeltaPort | None,
        role_id: str,
    ) -> None:
        """检测流式能力并创建本步的增量投影器。"""
        self._provider = provider
        self._say_stream = say_stream
        self._role_id = role_id
        self._stream = getattr(provider, "stream", None)
        factory = getattr(response_parser, "stream_projection", None)
        self._projector = (
            factory()
            if say_stream is not None
            and callable(self._stream)
            and callable(factory)
            else None
        )
        self._parts: list[str] = []

    @property
    def available(self) -> bool:
        """provider、投影器和输出端口是否共同支持流式。"""
        return self._projector is not None

    @property
    def partial_say(self) -> str:
        """本步已经流出的台词；中断路径用它生成部分结果。"""
        return "".join(self._parts)

    async def run(self, request: LLMRequest) -> LLMResponse:
        """消费一次 provider 流，投影 say 增量并返回完整响应。

        timeout_seconds 只约束等待下一个模型块的时间；下游投影/交付耗时
        不计入模型预算，输出端口慢不会误杀健康的流。
        """
        projector = self._projector
        if projector is None:
            raise RuntimeError("StreamingCompletion 不可用")
        final: LLMResponse | None = None
        parts: list[str] = []
        loop = asyncio.get_running_loop()
        deadline = (
            loop.time() + request.timeout_seconds
            if request.timeout_seconds is not None
            else None
        )
        iterator = self._stream(request).__aiter__()
        while True:
            remaining = (
                deadline - loop.time() if deadline is not None else None
            )
            if remaining is not None and remaining <= 0:
                raise asyncio.TimeoutError("provider 流式总超时")
            try:
                if remaining is None:
                    chunk = await iterator.__anext__()
                else:
                    chunk = await asyncio.wait_for(
                        iterator.__anext__(), remaining
                    )
            except StopAsyncIteration:
                break
            if not isinstance(chunk, LLMStreamChunk):
                raise TypeError(
                    "StreamingProviderProtocol 必须产出 LLMStreamChunk"
                )
            if chunk.text:
                parts.append(chunk.text)
                piece = projector.feed(chunk.text)
                if piece:
                    await self._project(piece)
            if chunk.response is not None:
                if not isinstance(chunk.response, LLMResponse):
                    raise TypeError("LLMStreamChunk.response 必须是 LLMResponse")
                final = chunk.response
        text = "".join(parts)
        if final is None:
            return LLMResponse(text=text)
        if not final.text and text:
            final.text = text
        if not parts and final.text:
            piece = projector.feed(final.text)
            if piece:
                await self._project(piece)
        return final

    async def _project(self, piece: str) -> None:
        """记录并投影一段台词；输出失败只记录，不阻断模型生成。"""
        self._parts.append(piece)
        try:
            await self._say_stream.say_delta(piece)
        except Exception:
            log.exception("[%s] 流式台词投影失败", self._role_id)


__all__ = ["StreamingCompletion"]
