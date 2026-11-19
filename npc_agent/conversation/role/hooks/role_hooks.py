"""角色内部钩子：只属于 role 域。

这些钩子不通过表层 PluginAPI 暴露；每个 Role 持有自己的 RoleHooks，可以挂
全局默认 parent 和角色级增量。四类位置：上下文组装后/请求模型前、解析前后、
工具前后。上下文 contributor 也归本层，经 RoleHookAPI.register_contributor
注册，与钩子一起在 close() 时撤销。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from npc_agent.shared.hook_bus import HookBus
from npc_agent.shared.tool_contracts import ToolCallContext, ToolExchange

if TYPE_CHECKING:
    from npc_agent.conversation.role.types import ContextBuild
    from npc_agent.shared.llm_messages import LLMRequest
    from npc_agent.shared.response import RoleResponse


class RoleHooks:
    def __init__(self, parent: "RoleHooks | None" = None) -> None:
        self._bus = HookBus()
        self._parent = parent

    # -- 上下文 / 模型请求 ------------------------------------------------

    def on_after_context_build(self, fn: Callable) -> Callable[[], None]:
        return self._bus.on_transform("after_context_build", fn)

    async def after_context_build(self, build: "ContextBuild") -> "ContextBuild":
        build = await self._bus.transform("after_context_build", build)
        if self._parent is not None:
            build = await self._parent.after_context_build(build)
        return build

    def on_before_llm_request(self, fn: Callable) -> Callable[[], None]:
        return self._bus.on_transform("before_llm_request", fn)

    async def before_llm_request(self, request: "LLMRequest") -> "LLMRequest":
        request = await self._bus.transform("before_llm_request", request)
        if self._parent is not None:
            request = await self._parent.before_llm_request(request)
        return request

    # -- 模型输出 ---------------------------------------------------------

    def on_before_parse(self, fn: Callable) -> Callable[[], None]:
        return self._bus.on_transform("before_parse", fn)

    async def before_parse(self, raw: str) -> str:
        raw = await self._bus.transform("before_parse", raw)
        if self._parent is not None:
            raw = await self._parent.before_parse(raw)
        return raw

    def on_after_parse(self, fn: Callable) -> Callable[[], None]:
        return self._bus.on_transform("after_parse", fn)

    async def after_parse(self, response: "RoleResponse") -> "RoleResponse":
        response = await self._bus.transform("after_parse", response)
        if self._parent is not None:
            response = await self._parent.after_parse(response)
        return response

    # -- 工具 -------------------------------------------------------------

    def on_before_tool_call(self, fn: Callable) -> Callable[[], None]:
        return self._bus.on_gate("before_tool_call", fn)

    async def before_tool_call(self, context: ToolCallContext) -> bool:
        if not await self._bus.gate("before_tool_call", context):
            return False
        if self._parent is not None:
            return await self._parent.before_tool_call(context)
        return True

    def on_after_tool_call(self, fn: Callable) -> Callable[[], None]:
        return self._bus.on_transform("after_tool_call", fn)

    async def after_tool_call(self, exchange: ToolExchange) -> ToolExchange:
        exchange = await self._bus.transform("after_tool_call", exchange)
        if self._parent is not None:
            exchange = await self._parent.after_tool_call(exchange)
        return exchange
