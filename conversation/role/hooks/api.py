"""角色内部钩子注册入口：只暴露六个固定相位。

与表层 PluginAPI 分开，这里看不到节点、边和调度。插件只能注册六个固定
回调；长期上下文来源由开发者通过 Pipeline 装配，不在此开放。钩子接口在
conversation/role/protocols.py，本模块只负责注册与撤销。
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
        BeforeToolCall,
        RoleHooksPort,
        ToolLoopContinue,
    )


class RoleHookAPI:
    """面向角色域插件的注册入口；关闭时逆序撤销所有订阅。"""

    def __init__(self, hooks: "RoleHooksPort") -> None:
        """绑定钩子总线。"""
        self._hooks = hooks
        self._subscriptions: list[Callable[[], None]] = []

    def _track(self, unsub: Callable[[], None]) -> Callable[[], None]:
        """记录撤销句柄，供 close() 统一清理。"""
        self._subscriptions.append(unsub)
        return unsub

    def on_after_context_build(
        self, fn: "AfterContextBuild"
    ) -> Callable[[], None]:
        """注册上下文组装后的变换钩子。"""
        return self._track(self._hooks.on_after_context_build(fn))

    def on_before_llm_request(
        self, fn: "BeforeLLMRequest"
    ) -> Callable[[], None]:
        """注册发起模型请求前的参数变换钩子。"""
        return self._track(self._hooks.on_before_llm_request(fn))

    def on_after_parse(self, fn: "AfterParse") -> Callable[[], None]:
        """注册解析完成后的变换钩子。"""
        return self._track(self._hooks.on_after_parse(fn))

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
        """逆序撤销本 API 注册的所有钩子。"""
        for unsub in reversed(self._subscriptions):
            unsub()
        self._subscriptions.clear()
