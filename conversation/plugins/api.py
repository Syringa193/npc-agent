"""表层插件 API：固定相位注册点，由 runtime 全权调度。

每个插件独占一个 API；注册由 API 账本统一记录，close() 时逆序撤销；事件订阅
额外返回退订句柄。接缝先于核心默认动作触发（闸门先于激活、ORDER/READY 先于
派发、提交前策略先于写历史、路由中间件先于投递），因此插件可以拦截默认行为。
边变更只走 runtime.update_edge，API 不提供绕过门面对账的加删边入口。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from typing import TYPE_CHECKING, Any

from conversation.actions import ActionCodec, ActionRegistry
from conversation.effects import EffectRegistry
from conversation.role.agent.tools import ToolRegistry
from conversation.types import (
    ActivationStrategy,
    Effect,
    EffectCodec,
    EffectDrop,
    EffectReceipt,
    EventStream,
)

from .precommit import PrecommitChain

if TYPE_CHECKING:
    from conversation.activation.binding import ActivationBindings


class PluginAPI:
    """单个插件独占的表层注册账本。"""

    def __init__(
        self,
        *,
        events: EventStream,
        views: Any,
        tool_registry: ToolRegistry,
        activation: "ActivationBindings",
        precommit_policy: PrecommitChain,
        effect_registry: EffectRegistry,
        action_registry: ActionRegistry,
        register_scheduler_order: Callable,
        register_scheduler_readiness: Callable,
        register_route_middleware: Callable,
        deliver_effect: Callable,
        spawn: Callable,
        spawn_group: Callable | None = None,
        claim_registration: Callable | None = None,
    ) -> None:
        """保存 runtime 提供的注册入口并初始化撤销账本。"""
        self._events = events
        self._views = views
        self._tool_registry = tool_registry
        self._activation = activation
        self._precommit_policy = precommit_policy
        self._effect_registry = effect_registry
        self._action_registry = action_registry
        self._register_scheduler_order = register_scheduler_order
        self._register_scheduler_readiness = register_scheduler_readiness
        self._register_route_middleware = register_route_middleware
        self._deliver_effect = deliver_effect
        self._spawn = spawn
        self._spawn_group = spawn_group
        self._claim_registration = claim_registration
        self._claims: list[Callable[[], None]] = []
        self._subscriptions: list[Callable[[], None]] = []
        self._registrations: list[Callable[[], None]] = []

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

    def _claim(self, kind: str, name: str) -> bool:
        """占用一个注册点；另一个插件已经先注册时跳过并告警。"""
        if self._claim_registration is None:
            return True
        release = self._claim_registration(kind, name, self)
        if release is None:
            return False
        self._claims.append(release)
        return True

    def register_tool(
        self,
        name: str,
        handler: Callable,
        *,
        description: str = "",
        schema: dict | None = None,
    ) -> None:
        """注册角色工具处理器、说明与参数 schema。"""
        if not self._claim("tool", name):
            return
        self._track(
            self._tool_registry.register(
                name,
                handler,
                description=description,
                schema=schema,
            )
        )

    def register_activation_policy(self, policy: ActivationStrategy) -> None:
        """注册全局激活策略（S1，所有角色共享）；策略返回 activate 与强度决策。"""
        self._track(self._activation.register_global_policy(policy))

    def set_default_activation_strategy(
        self, strategy: ActivationStrategy | None
    ) -> None:
        """设置未覆盖角色使用的默认激活策略；None 表示不设默认。"""
        previous = self._activation.set_default_strategy(strategy)
        self._track(
            lambda: self._activation.set_default_strategy(previous)
        )

    def set_role_activation_strategy(
        self, role_id: str, strategy: ActivationStrategy | None
    ) -> None:
        """为单个角色绑定激活策略；None 清除覆盖并回退默认。"""
        previous = self._activation.set_role_strategy(role_id, strategy)
        self._track(
            lambda: self._activation.set_role_strategy(role_id, previous)
        )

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
        if not self._claim("effect", kind):
            return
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
        if not self._claim("action", name):
            return
        self._track(self._action_registry.register(name, codec))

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
        return self._spawn(
            self._deliver_effect(effect),
            trace_id=str(effect.meta.get("trace_id", "")),
        )

    def spawn(
        self,
        awaitable: Awaitable[Any],
        *,
        owner: str = "",
        needs: tuple[asyncio.Future, ...] = (),
        blocks_next_turn: bool = False,
        cancel_on: str = "",
        background: bool = False,
        trace_id: str = "",
    ) -> asyncio.Future:
        """运行一个可跟踪的派生协程，并声明依赖、屏障与取消时机。"""
        return self._spawn(
            awaitable,
            owner=owner,
            needs=needs,
            blocks_next_turn=blocks_next_turn,
            cancel_on=cancel_on,
            background=background,
            trace_id=trace_id,
        )

    def spawn_group(
        self,
        awaitables: Iterable[Awaitable[Any]],
        *,
        strategy: str = "all_settled",
        owner: str = "",
        blocks_next_turn: bool = False,
        cancel_on: str = "",
        background: bool = False,
        trace_id: str = "",
    ) -> asyncio.Future:
        """运行任务组；strategy=all_settled/fail_fast。"""
        if self._spawn_group is None:
            raise RuntimeError("当前 host 不支持任务组")
        return self._spawn_group(
            awaitables,
            strategy=strategy,
            owner=owner,
            blocks_next_turn=blocks_next_turn,
            cancel_on=cancel_on,
            background=background,
            trace_id=trace_id,
        )

    # -- 只读视图 --------------------------------------------------------
    @property
    def views(self) -> Any:
        """PluginViews：roles/topology/runtimes/scheduler/game/records 只读端口。"""
        return self._views

    def close(self) -> None:
        """逆序撤销注册与事件订阅。"""
        for handle in reversed(self._registrations):
            handle()
        self._registrations.clear()
        for unsub in reversed(self._subscriptions):
            unsub()
        self._subscriptions.clear()
        for release in reversed(self._claims):
            release()
        self._claims.clear()
