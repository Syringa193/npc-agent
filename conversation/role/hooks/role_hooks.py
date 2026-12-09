"""角色内部钩子：全角色共享一条链式总线。

transform 支持链式改写，tool gate 全部通过才放行；HookBus 负责隔离回调异常。
钩子只接收回合令牌，不感知角色级实例或节点状态。
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from conversation.role.types import (
    AssembledContext,
    LLMRequestOptions,
    ParsedResponse,
    RoleHookContext,
    ToolCallContext,
    ToolExchange,
    ToolLoopState,
)

from .hook_bus import HookBus

if TYPE_CHECKING:
    from conversation.role.protocols import (
        AfterContextBuild,
        AfterParse,
        AfterToolCall,
        BeforeLLMRequest,
        BeforeToolCall,
        ToolLoopContinue,
    )


class RoleHooks:
    """全角色共享的钩子总线。

    transform 可链式改写；gate 必须全部返回 bool True 才放行。解析与结果路由由
    装配期能力注入，不属于角色 hooks。
    """

    def __init__(self) -> None:
        """创建空总线。"""
        self._bus = HookBus()

    @staticmethod
    def _adapt_transform(fn: Callable) -> Callable:
        """把内部上下文载荷对适配成可链式变换的双参数回调。"""

        async def invoke(payload: tuple[Any, Any]) -> Any:
            """解包上下文并等待同步或异步变换结果。"""
            context, value = payload
            result = fn(context, value)
            if inspect.isawaitable(result):
                result = await result
            return context, value if result is None else result

        return invoke

    @staticmethod
    def _adapt_gate(fn: Callable) -> Callable:
        """把内部上下文载荷对适配成双参数闸门回调。"""

        async def invoke(payload: tuple[Any, Any]) -> bool:
            """解包回合上下文与闸门载荷并等待回调结果。"""
            context, value = payload
            result = fn(context, value)
            if inspect.isawaitable(result):
                result = await result
            if not isinstance(result, bool):
                raise TypeError("角色闸门钩子必须返回 bool")
            return result

        return invoke

    # -- 上下文 / 模型请求 ------------------------------------------------

    def on_after_context_build(
        self, fn: "AfterContextBuild"
    ) -> Callable[[], None]:
        """注册上下文组装后的变换钩子。"""
        return self._bus.on_transform("after_context_build", self._adapt_transform(fn))

    async def after_context_build(
        self, context: RoleHookContext, build: "AssembledContext"
    ) -> "AssembledContext":
        """依次执行上下文变换。"""
        _, build = await self._bus.transform(
            "after_context_build", (context, build)
        )
        if not isinstance(build, AssembledContext):
            raise TypeError("after_context_build 必须返回 AssembledContext")
        return build

    def on_before_llm_request(
        self, fn: "BeforeLLMRequest"
    ) -> Callable[[], None]:
        """注册模型请求前的变换钩子。"""
        return self._bus.on_transform("before_llm_request", self._adapt_transform(fn))

    async def before_llm_request(
        self, context: RoleHookContext, options: LLMRequestOptions
    ) -> LLMRequestOptions:
        """依次执行请求参数变换。"""
        _, options = await self._bus.transform(
            "before_llm_request", (context, options)
        )
        if not isinstance(options, LLMRequestOptions):
            raise TypeError("before_llm_request 必须返回 LLMRequestOptions")
        return options

    # -- 模型输出 ---------------------------------------------------------

    def on_after_parse(self, fn: "AfterParse") -> Callable[[], None]:
        """注册解析后的响应变换钩子。"""
        return self._bus.on_transform("after_parse", self._adapt_transform(fn))

    async def after_parse(
        self, context: RoleHookContext, response: "ParsedResponse"
    ) -> "ParsedResponse":
        """依次执行响应变换。"""
        _, response = await self._bus.transform(
            "after_parse", (context, response)
        )
        if not isinstance(response, ParsedResponse):
            raise TypeError("after_parse 必须返回 ParsedResponse")
        return response

    # -- 工具 -------------------------------------------------------------

    def on_before_tool_call(
        self, fn: "BeforeToolCall"
    ) -> Callable[[], None]:
        """注册工具调用前的放行钩子。"""
        return self._bus.on_gate("before_tool_call", self._adapt_gate(fn))

    async def before_tool_call(
        self, context: RoleHookContext, call_context: ToolCallContext
    ) -> bool:
        """所有放行钩子通过才允许调用工具。"""
        return await self._bus.gate(
            "before_tool_call", (context, call_context)
        )

    def on_after_tool_call(
        self, fn: "AfterToolCall"
    ) -> Callable[[], None]:
        """注册工具调用后的结果变换钩子。"""
        return self._bus.on_transform("after_tool_call", self._adapt_transform(fn))

    async def after_tool_call(
        self, context: RoleHookContext, exchange: ToolExchange
    ) -> ToolExchange:
        """依次执行工具结果变换。"""
        _, exchange = await self._bus.transform(
            "after_tool_call", (context, exchange)
        )
        if not isinstance(exchange, ToolExchange):
            raise TypeError("after_tool_call 必须返回 ToolExchange")
        return exchange

    def on_tool_loop_continue(
        self, fn: "ToolLoopContinue"
    ) -> Callable[[], None]:
        """注册工具结果回填后的继续决策钩子。"""
        return self._bus.on_gate("tool_loop_continue", self._adapt_gate(fn))

    async def tool_loop_continue(
        self, context: RoleHookContext, state: ToolLoopState
    ) -> bool:
        """所有继续闸门通过才请求下一次模型。"""
        return await self._bus.gate("tool_loop_continue", (context, state))
