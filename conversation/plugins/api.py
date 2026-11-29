"""表层插件 API：固定相位注册点，由 runtime 全权调度。

每个插件独占一个 API；所有注册返回撤销句柄，close() 时逆序撤销。接缝先于
核心默认动作触发（闸门先于激活、ORDER/READY 先于派发、提交前策略先于写历史、
路由中间件先于投递），因此插件可以拦截默认行为。边变更只走 runtime.update_edge，
API 不提供绕过门面对账的加删边入口。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from conversation.actions import ActionCodec, ActionRegistry
from conversation.effects import EffectRegistry
from conversation.event_stream import EventStream
from conversation.plugins.policy_chains import (
    BusyPolicyChain,
    GateChain,
    PrecommitChain,
)
from conversation.tool_registry import ToolRegistry
from conversation.role.types import RoleUpdateRegistry
from conversation.types import Effect, EffectCodec, EffectDrop, EffectReceipt


class PluginAPI:
    """单个插件独占的表层注册账本。"""

    def __init__(
        self,
        *,
        events: EventStream,
        views: Any,
        tool_registry: ToolRegistry,
        activation_gate: GateChain,
        busy_policy: BusyPolicyChain,
        precommit_policy: PrecommitChain,
        effect_registry: EffectRegistry,
        action_registry: ActionRegistry,
        role_updates: RoleUpdateRegistry,
        register_scheduler_order: Callable,
        register_scheduler_readiness: Callable,
        register_route_middleware: Callable,
        deliver_effect: Callable,
        spawn: Callable,
    ) -> None:
        """保存 runtime 提供的注册入口并初始化撤销账本。"""
        self._events = events
        self._views = views
        self._tool_registry = tool_registry
        self._activation_gate = activation_gate
        self._busy_policy = busy_policy
        self._precommit_policy = precommit_policy
        self._effect_registry = effect_registry
        self._action_registry = action_registry
        self._role_updates = role_updates
        self._register_scheduler_order = register_scheduler_order
        self._register_scheduler_readiness = register_scheduler_readiness
        self._register_route_middleware = register_route_middleware
        self._deliver_effect = deliver_effect
        self._spawn = spawn
        self._subscriptions: list[Callable[[], None]] = []
        self._registrations: list[Callable[[], None]] = []

    @property
    def records(self) -> Any:
        """返回插件可读写的有序记录接口。"""
        return self._views.records

    # -- 只读事件流 ------------------------------------------------------
    def on_event(self, event_cls: type, fn: Callable) -> Callable[[], None]:
        """订阅某个事件类型，返回退订函数。"""
        unsub = self._events.on_event(event_cls, fn)
        self._subscriptions.append(unsub)
        return unsub

    def on_observe(self, name: str, fn: Callable) -> Callable[[], None]:
        """按稳定名称订阅事件，返回退订函数。"""
        unsub = self._events.on_observe(name, fn)
        self._subscriptions.append(unsub)
        return unsub

    # -- 固定相位 --------------------------------------------------------
    def _track(self, handle: Callable[[], None] | None) -> None:
        """把注册返回的撤销句柄记入插件账本。"""
        if handle is not None:
            self._registrations.append(handle)

    def register_tool(
        self,
        name: str,
        handler: Callable,
        *,
        description: str = "",
        schema: dict | None = None,
    ) -> None:
        """注册角色工具处理器、说明与参数 schema。"""
        self._track(
            self._tool_registry.register(
                name,
                handler,
                description=description,
                schema=schema,
            )
        )

    def register_activation_policy(self, policy: Callable) -> None:
        """注册统一激活策略（S1，先于 AUTO 激活）；必须返回 Activation。"""
        self._track(self._activation_gate.register(policy))

    def register_busy_policy(self, policy: Callable) -> None:
        """注册忙时准入策略（S10，返回 replace/defer）。"""
        self._track(self._busy_policy.register(policy))

    def register_precommit_policy(self, policy: Callable) -> None:
        """注册提交前策略；返回 PreparedTurn 改写，None 拒绝。"""
        self._track(self._precommit_policy.register(policy))

    def register_route_middleware(
        self,
        middleware: Callable[[Effect], Effect | EffectDrop | None],
        *,
        source_id: str | None = None,
        target_id: str | None = None,
    ) -> None:
        """注册按边过滤的效果路由中间件，支持改写或带原因丢弃。"""
        self._track(
            self._register_route_middleware(
                middleware, source_id=source_id, target_id=target_id
            )
        )

    def register_effect(
        self,
        kind: str,
        handler: Callable,
        description: str = "",
        *,
        declarable: bool = False,
        codec: EffectCodec | None = None,
    ) -> None:
        """注册效果 handler 与可选 codec，并显式控制模型可声明性。"""
        self._track(
            self._effect_registry.register(
                kind,
                handler,
                description,
                declarable=declarable,
                codec=codec,
            )
        )

    def register_action(self, name: str, codec: ActionCodec) -> None:
        """注册一种 LLM 可输出动作的解析 codec 与 schema。"""
        self._track(self._action_registry.register(name, codec))

    def register_role_update(
        self,
        kind: str,
        handler: Callable,
        *,
        schema: dict | None = None,
        declarable: bool = False,
    ) -> None:
        """注册角色更新处理器与可选模型声明元数据。"""
        self._track(
            self._role_updates.register(
                kind,
                handler,
                schema=schema,
                declarable=declarable,
            )
        )

    def register_scheduler_order(
        self, order: Callable[[list], list]
    ) -> None:
        """注册稳定排序策略；多个策略按注册顺序组合。"""
        self._track(self._register_scheduler_order(order))

    def register_scheduler_readiness(self, readiness: Callable) -> None:
        """注册就绪谓词；全部通过才允许派发。"""
        self._track(self._register_scheduler_readiness(readiness))

    # -- 执行 ------------------------------------------------------------
    def deliver_effect(self, effect: Effect) -> Awaitable[EffectReceipt]:
        """投递 effect 并返回受理回执；这是节点间影响的统一入口。"""
        return self._deliver_effect(effect)

    def deliver_effect_later(self, effect: Effect) -> Awaitable[EffectReceipt]:
        """后台投递 effect；任务由 PluginHost 跟踪，wait_idle 会等待。"""
        return self._spawn(self._deliver_effect(effect))

    def spawn(self, awaitable: Awaitable[Any]) -> asyncio.Future:
        """运行一个可跟踪的后台协程；用于事件回调里派生工作。"""
        return self._spawn(awaitable)

    # -- 只读视图 --------------------------------------------------------
    @property
    def views(self) -> Any:
        """PluginViews：roles/topology/runtimes/scheduler/events 只读端口。"""
        return self._views

    def close(self) -> None:
        """逆序撤销注册与事件订阅。"""
        for handle in reversed(self._registrations):
            handle()
        self._registrations.clear()
        for unsub in reversed(self._subscriptions):
            unsub()
        self._subscriptions.clear()
