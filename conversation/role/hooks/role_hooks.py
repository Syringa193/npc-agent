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
    LLMRequest,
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
        BeforeParse,
        BeforeToolCall,
        ResponseParse,
        ResultRouter,
        RoleHooksStack,
        ToolLoopContinue,
    )


class RoleHooks:
    """角色级钩子总线，本角色增量先于 parent 全局默认执行。

    transform 可链式改写；gate 必须全部返回 bool True 才放行。parser/router 按
    本层到 parent 查找最近覆盖，未被覆盖时才使用注入的默认实现。
    """

    def __init__(self, parent: "RoleHooksStack | None" = None) -> None:
        """创建空总线，并可挂一个全局 parent。"""
        self._bus = HookBus()
        self._parent = parent
        self._response_parsers: list[tuple[object, "ResponseParse"]] = []
        self._result_routers: list[tuple[object, "ResultRouter"]] = []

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
        self, context: RoleHookContext, request: "LLMRequest"
    ) -> "LLMRequest":
        """依次执行本角色与 parent 的请求变换。"""
        _, request = await self._bus.transform(
            "before_llm_request", (context, request)
        )
        if self._parent is not None:
            request = await self._parent.before_llm_request(context, request)
        if not isinstance(request, LLMRequest):
            raise TypeError("before_llm_request 必须返回 LLMRequest")
        return request

    # -- 模型输出 ---------------------------------------------------------

    def on_before_parse(self, fn: "BeforeParse") -> Callable[[], None]:
        """注册解析前的原始文本清洗钩子。"""
        return self._bus.on_transform("before_parse", self._adapt_transform(fn))

    async def before_parse(self, context: RoleHookContext, raw: str) -> str:
        """依次执行本角色与 parent 的文本清洗。"""
        _, raw = await self._bus.transform("before_parse", (context, raw))
        if self._parent is not None:
            raw = await self._parent.before_parse(context, raw)
        if not isinstance(raw, str):
            raise TypeError("before_parse 必须返回 str")
        return raw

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

    def register_response_parse(
        self, parser: "ResponseParse"
    ) -> Callable[[], None]:
        """替换本层模型格式 parser；撤销时恢复先前实现。"""
        token = object()
        self._response_parsers.append((token, parser))

        def remove() -> None:
            """移除本次注册的模型格式 parser。"""
            self._response_parsers[:] = [
                item for item in self._response_parsers if item[0] is not token
            ]

        return remove

    def response_parse(self, default: "ResponseParse") -> "ResponseParse":
        """按角色层到 parent 查找覆盖，否则使用注入的默认 parser。"""
        for _, parser in reversed(self._response_parsers):
            return parser
        if self._parent is not None:
            return self._parent.response_parse(default)
        return default

    def register_result_router(
        self, router: "ResultRouter"
    ) -> Callable[[], None]:
        """替换本层结果路由器；撤销时恢复先前实现。"""
        token = object()
        self._result_routers.append((token, router))

        def remove() -> None:
            """移除本次注册的结果路由器。"""
            self._result_routers[:] = [
                item for item in self._result_routers if item[0] is not token
            ]

        return remove

    def result_router(self, default: "ResultRouter") -> "ResultRouter":
        """按角色层到 parent 查找覆盖，否则使用注入的默认路由器。"""
        for _, router in reversed(self._result_routers):
            return router
        if self._parent is not None:
            return self._parent.result_router(default)
        return default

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
