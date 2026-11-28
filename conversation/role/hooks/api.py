"""角色内部钩子 API：只暴露上下文、模型、解析与工具钩子。

与表层 PluginAPI 分开，这里看不到节点、边和调度。contributor 与回调一起
由 API 跟踪，关闭时逆序撤销，避免默认组件残留到后续装配。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from conversation.role.protocols import (
        AfterContextBuild,
        AfterParse,
        AfterToolCall,
        BeforeLLMRequest,
        BeforeParse,
        BeforeToolCall,
        ContextContributor,
        ContextPipeline,
        ResponseParse,
        ResultRouter,
        RoleHooksRegistry,
        ToolLoopContinue,
    )


class RoleHookAPI:
    """面向角色域插件的注册入口；关闭时逆序撤销所有订阅。"""

    def __init__(
        self, hooks: "RoleHooksRegistry", *, builder: "ContextPipeline"
    ) -> None:
        """绑定钩子总线与上下文组装器。"""
        self._hooks = hooks
        self._builder = builder
        self._subscriptions: list[Callable[[], None]] = []

    def _track(self, unsub: Callable[[], None]) -> Callable[[], None]:
        """记录撤销句柄，供 close() 统一清理。"""
        self._subscriptions.append(unsub)
        return unsub

    def register_contributor(
        self, contributor: "ContextContributor"
    ) -> Callable[[], None]:
        """注册一个上下文来源；与钩子一起在 close() 时撤销。"""
        return self._track(self._builder.register(contributor))

    def on_after_context_build(
        self, fn: "AfterContextBuild"
    ) -> Callable[[], None]:
        """注册上下文组装后的变换钩子。"""
        return self._track(self._hooks.on_after_context_build(fn))

    def on_before_llm_request(
        self, fn: "BeforeLLMRequest"
    ) -> Callable[[], None]:
        """注册发起模型请求前的变换钩子。"""
        return self._track(self._hooks.on_before_llm_request(fn))

    def on_before_parse(self, fn: "BeforeParse") -> Callable[[], None]:
        """注册解析模型输出前的清洗钩子。"""
        return self._track(self._hooks.on_before_parse(fn))

    def on_after_parse(self, fn: "AfterParse") -> Callable[[], None]:
        """注册解析完成后的变换钩子。"""
        return self._track(self._hooks.on_after_parse(fn))

    def register_response_parse(
        self, parser: "ResponseParse"
    ) -> Callable[[], None]:
        """替换模型输出格式 parser；关闭时恢复先前实现。"""
        return self._track(self._hooks.register_response_parse(parser))

    def register_result_router(
        self, router: "ResultRouter"
    ) -> Callable[[], None]:
        """替换 Role 层结果路由器；关闭时恢复先前实现。"""
        return self._track(self._hooks.register_result_router(router))

    def on_before_tool_call(
        self, fn: "BeforeToolCall"
    ) -> Callable[[], None]:
        """注册工具调用前的放行钩子。"""
        return self._track(self._hooks.on_before_tool_call(fn))

    def on_after_tool_call(
        self, fn: "AfterToolCall"
    ) -> Callable[[], None]:
        """注册工具调用后的结果变换钩子。"""
        return self._track(self._hooks.on_after_tool_call(fn))

    def on_tool_loop_continue(
        self, fn: "ToolLoopContinue"
    ) -> Callable[[], None]:
        """注册工具结果回填后的继续决策钩子。"""
        return self._track(self._hooks.on_tool_loop_continue(fn))

    def close(self) -> None:
        """逆序撤销本 API 注册的所有钩子与来源。"""
        for unsub in reversed(self._subscriptions):
            unsub()
        self._subscriptions.clear()
