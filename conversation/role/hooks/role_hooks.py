"""角色内部钩子：角色级增量与全局 parent 的链式执行。

每个 Role 持有自己的 RoleHooks，可挂全局默认 parent。transform 支持链式
改写，tool gate 全部通过才放行；HookBus 负责隔离回调异常。
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from conversation.role.hooks.hook_bus import HookBus
from conversation.role.types import (
    ContextBuild,
    LLMRequestOptions,
    ModelResponse,
    RoleHookContext,
    ToolCallContext,
    ToolExchange,
    ToolLoopState,
)

if TYPE_CHECKING:
    from conversation.role.protocols import (
        AfterContextBuild,
        AfterParse,
        AfterToolCall,
        BeforeLLMRequest,
        BeforeToolCall,
        RoleHooksStack,
        ToolLoopContinue,
    )


class RoleHooks:
    """角色级钩子总线，本角色增量先于 parent 全局默认执行。

    transform 可链式改写；gate 必须全部返回 bool True 才放行。解析与结果路由由
    装配期能力注入，不属于角色 hooks。
    """

    def __init__(self, parent: "RoleHooksStack | None" = None) -> None:
        """创建空总线，并可挂一个全局 parent。"""
        self._bus = HookBus()
        self._parent = parent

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
        self, context: RoleHookContext, build: "ContextBuild"
    ) -> "ContextBuild":
        """依次执行本角色与 parent 的上下文变换。"""
        _, build = await self._bus.transform(
            "after_context_build", (context, build)
        )
        if self._parent is not None:
            build = await self._parent.after_context_build(context, build)
        if not isinstance(build, ContextBuild):
            raise TypeError("after_context_build 必须返回 ContextBuild")
        return build

    def on_before_llm_request(
        self, fn: "BeforeLLMRequest"
    ) -> Callable[[], None]:
        """注册模型请求前的变换钩子。"""
        return self._bus.on_transform("before_llm_request", self._adapt_transform(fn))

    async def before_llm_request(
        self, context: RoleHookContext, options: LLMRequestOptions
    ) -> LLMRequestOptions:
        """依次执行本角色与 parent 的请求参数变换。"""
        _, options = await self._bus.transform(
            "before_llm_request", (context, options)
        )
        if self._parent is not None:
            options = await self._parent.before_llm_request(context, options)
        if not isinstance(options, LLMRequestOptions):
            raise TypeError("before_llm_request 必须返回 LLMRequestOptions")
        return options

    # -- 模型输出 ---------------------------------------------------------

    def on_after_parse(self, fn: "AfterParse") -> Callable[[], None]:
        """注册解析后的响应变换钩子。"""
        return self._bus.on_transform("after_parse", self._adapt_transform(fn))

    async def after_parse(
        self, context: RoleHookContext, response: "ModelResponse"
    ) -> "ModelResponse":
        """依次执行本角色与 parent 的响应变换。"""
        _, response = await self._bus.transform(
            "after_parse", (context, response)
        )
        if self._parent is not None:
            response = await self._parent.after_parse(context, response)
        if not isinstance(response, ModelResponse):
            raise TypeError("after_parse 必须返回 ModelResponse")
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
        if not await self._bus.gate("before_tool_call", (context, call_context)):
            return False
        if self._parent is not None:
            return await self._parent.before_tool_call(context, call_context)
        return True

    def on_after_tool_call(
        self, fn: "AfterToolCall"
    ) -> Callable[[], None]:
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
        if not await self._bus.gate("tool_loop_continue", (context, state)):
            return False
        if self._parent is not None:
            return await self._parent.tool_loop_continue(context, state)
        return True
