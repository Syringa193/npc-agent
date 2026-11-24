"""角色内部钩子：只属于 role 域。

这些钩子不通过表层 PluginAPI 暴露；每个 Role 持有自己的 RoleHooks，可以挂
全局默认 parent 和角色级增量。回调统一接收 RoleHookContext 与局部载荷，位置包括：
上下文组装后/请求模型前、解析前后、工具前后。上下文 contributor 也归本层，
经 RoleHookAPI.register_contributor 注册，与钩子一起在 close() 时撤销。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from conversation.hook_bus import HookBus
from conversation.role.types import RoleHookContext, ToolCallContext, ToolExchange

if TYPE_CHECKING:
    from conversation.role.context.builder import ContextBuild
    from conversation.types import LLMRequest
    from conversation.types import RoleResponse


class RoleHooks:
    """角色级钩子总线；按 parent 链先执行本角色增量，再执行全局默认。"""

    def __init__(self, parent: "RoleHooks | None" = None) -> None:
        """创建空总线，并可挂一个全局 parent。"""
        self._bus = HookBus()
        self._parent = parent

    @staticmethod
    def _adapt_transform(fn: Callable) -> Callable:
        """把内部上下文载荷对适配成可链式变换的双参数回调。"""
        def invoke(payload):
            """解包上下文并保留插件返回的新载荷。"""
            context, value = payload
            result = fn(context, value)
            return context, value if result is None else result

        return invoke

    @staticmethod
    def _adapt_gate(fn: Callable) -> Callable:
        """把内部上下文载荷对适配成双参数闸门回调。"""
        def invoke(payload):
            """解包回合上下文与闸门载荷并调用插件。"""
            context, value = payload
            return fn(context, value)

        return invoke

    # -- 上下文 / 模型请求 ------------------------------------------------

    def on_after_context_build(self, fn: Callable) -> Callable[[], None]:
        """注册上下文组装后的变换钩子。"""
        return self._bus.on_transform("after_context_build", self._adapt_transform(fn))

    async def after_context_build(
        self, context: RoleHookContext, build: "ContextBuild"
    ) -> "ContextBuild":
        """依次执行本角色与 parent 的上下文变换。"""
        _, build = await self._bus.transform(
            "after_context_build", (context, build)
        )
        if self._parent is not None:
            build = await self._parent.after_context_build(context, build)
        return build

    def on_before_llm_request(self, fn: Callable) -> Callable[[], None]:
        """注册模型请求前的变换钩子。"""
        return self._bus.on_transform("before_llm_request", self._adapt_transform(fn))

    async def before_llm_request(
        self, context: RoleHookContext, request: "LLMRequest"
    ) -> "LLMRequest":
        """依次执行本角色与 parent 的请求变换。"""
        _, request = await self._bus.transform(
            "before_llm_request", (context, request)
        )
        if self._parent is not None:
            request = await self._parent.before_llm_request(context, request)
        return request

    # -- 模型输出 ---------------------------------------------------------

    def on_before_parse(self, fn: Callable) -> Callable[[], None]:
        """注册解析前的原始文本清洗钩子。"""
        return self._bus.on_transform("before_parse", self._adapt_transform(fn))

    async def before_parse(self, context: RoleHookContext, raw: str) -> str:
        """依次执行本角色与 parent 的文本清洗。"""
        _, raw = await self._bus.transform("before_parse", (context, raw))
        if self._parent is not None:
            raw = await self._parent.before_parse(context, raw)
        return raw

    def on_after_parse(self, fn: Callable) -> Callable[[], None]:
        """注册解析后的响应变换钩子。"""
        return self._bus.on_transform("after_parse", self._adapt_transform(fn))

    async def after_parse(
        self, context: RoleHookContext, response: "RoleResponse"
    ) -> "RoleResponse":
        """依次执行本角色与 parent 的响应变换。"""
        _, response = await self._bus.transform(
            "after_parse", (context, response)
        )
        if self._parent is not None:
            response = await self._parent.after_parse(context, response)
        return response

    # -- 工具 -------------------------------------------------------------

    def on_before_tool_call(self, fn: Callable) -> Callable[[], None]:
        """注册工具调用前的放行钩子。"""
        return self._bus.on_gate("before_tool_call", self._adapt_gate(fn))

    async def before_tool_call(
        self, context: RoleHookContext, call_context: ToolCallContext
    ) -> bool:
        """所有放行钩子通过才允许调用工具。"""
        if not await self._bus.gate("before_tool_call", (context, call_context)):
            return False
        if self._parent is not None:
            return await self._parent.before_tool_call(context, call_context)
        return True

    def on_after_tool_call(self, fn: Callable) -> Callable[[], None]:
        """注册工具调用后的结果变换钩子。"""
        return self._bus.on_transform("after_tool_call", self._adapt_transform(fn))

    async def after_tool_call(
        self, context: RoleHookContext, exchange: ToolExchange
    ) -> ToolExchange:
        """依次执行本角色与 parent 的工具结果变换。"""
        _, exchange = await self._bus.transform(
            "after_tool_call", (context, exchange)
        )
        if self._parent is not None:
            exchange = await self._parent.after_tool_call(context, exchange)
        return exchange
