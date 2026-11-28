"""表层插件宿主：runtime 持有实例，插件目录仍在 conversation/plugins。

插件注册集中在这里，执行由 runtime 在固定相位调用；graph/scheduler/role
不持有插件注册表，也不 import 本模块。所有依赖都必须由 runtime 显式注入，
宿主不创建任何静默替身。插件后台任务纳入 wait_idle，关闭时先取消并等待；
调度 ORDER/READY 撤销后恢复原有基础规则，不覆盖 runtime 的默认策略。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from conversation.actions import ActionRegistry
from conversation.effects import EffectRegistry
from conversation.event_stream import EventStream
from conversation.plugins.api import PluginAPI
from conversation.plugins.policy_chains import (
    BusyPolicyChain,
    GateChain,
    PrecommitChain,
)
from conversation.tool_registry import ToolRegistry
from conversation.role.types import RoleUpdateRegistry
from conversation.scheduler.rules import CompositeRule
from conversation.types import Effect, EffectDrop

log = logging.getLogger(__name__)


class PluginHost:
    """表层插件的注册中心与固定相位执行器。"""

    def __init__(
        self,
        *,
        events: EventStream,
        runtime: Any,
        tool_registry: ToolRegistry,
        activation_gate: GateChain,
        initiate_gate: GateChain,
        busy_policy: BusyPolicyChain,
        precommit_policy: PrecommitChain,
        effects: EffectRegistry,
        action_registry: ActionRegistry,
        role_updates: RoleUpdateRegistry,
    ) -> None:
        """保存 runtime 组件并初始化各类注册表。"""
        self.events = events
        self.runtime = runtime
        self.tool_registry = tool_registry
        self.activation_gate = activation_gate
        self.initiate_gate = initiate_gate
        self.busy_policy = busy_policy
        self.precommit_policy = precommit_policy
        self.effects = effects
        self.action_registry = action_registry
        self.role_updates = role_updates
        self._route_middlewares: list[tuple[str | None, str | None, Callable]] = []
        self._scheduler_orders: list[Callable] = []
        self._scheduler_readiness: list[Callable] = []
        self._scheduler_restore: Callable[[], None] | None = None
        self._background_tasks: set[asyncio.Future] = set()

    # -- 注册 ------------------------------------------------------------
    def register_route_middleware(
        self,
        middleware: Callable,
        *,
        source_id: str | None = None,
        target_id: str | None = None,
    ) -> Callable[[], None]:
        """注册带可选边过滤的效果中间件，返回撤销函数。"""
        entry = (source_id, target_id, middleware)
        self._route_middlewares.append(entry)

        def remove() -> None:
            """从中间件表中移除该条目。"""
            if entry in self._route_middlewares:
                self._route_middlewares.remove(entry)

        return remove

    def _rebuild_scheduler_rule(self) -> None:
        """按当前策略链重建组合规则；空链恢复原规则。"""
        if not self._scheduler_orders and not self._scheduler_readiness:
            if self._scheduler_restore is not None:
                restore = self._scheduler_restore
                self._scheduler_restore = None
                restore()
            return
        rule = CompositeRule(self._scheduler_orders, self._scheduler_readiness)
        if self._scheduler_restore is None:
            self._scheduler_restore = self.runtime.set_scheduler_rule(rule)
        else:
            self.runtime.set_scheduler_rule(rule)

    def register_scheduler_order(self, order: Callable) -> Callable[[], None]:
        """注册一个稳定排序策略，返回撤销函数。"""
        self._scheduler_orders.append(order)
        self._rebuild_scheduler_rule()

        def remove() -> None:
            """移除本次排序策略并重建组合规则。"""
            if order in self._scheduler_orders:
                self._scheduler_orders.remove(order)
            self._rebuild_scheduler_rule()

        return remove

    def register_scheduler_readiness(
        self, readiness: Callable
    ) -> Callable[[], None]:
        """注册一个就绪谓词，返回撤销函数。"""
        self._scheduler_readiness.append(readiness)
        self._rebuild_scheduler_rule()

        def remove() -> None:
            """移除本次就绪策略并重建组合规则。"""
            if readiness in self._scheduler_readiness:
                self._scheduler_readiness.remove(readiness)
            self._rebuild_scheduler_rule()

        return remove

    # -- API -------------------------------------------------------------
    def api(self) -> PluginAPI:
        """创建一个绑定本宿主的独立插件 API。"""
        return PluginAPI(
            events=self.events,
            views=self.runtime.plugin_views,
            tool_registry=self.tool_registry,
            activation_gate=self.activation_gate,
            initiate_gate=self.initiate_gate,
            busy_policy=self.busy_policy,
            precommit_policy=self.precommit_policy,
            effect_registry=self.effects,
            action_registry=self.action_registry,
            role_updates=self.role_updates,
            register_scheduler_order=self.register_scheduler_order,
            register_scheduler_readiness=self.register_scheduler_readiness,
            register_route_middleware=self.register_route_middleware,
            deliver_effect=self.runtime.deliver_effect,
            spawn=self.spawn,
        )

    # -- runtime 相位调用 ------------------------------------------------
    def spawn(self, awaitable: Awaitable[Any]) -> asyncio.Future:
        """跟踪一个插件后台协程；wait_idle 会等待它落地。"""
        task = asyncio.ensure_future(awaitable)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    async def route(self, effect: Effect) -> Effect | EffectDrop | None:
        """按注册顺序应用路由中间件；EffectDrop/None 表示丢弃。"""
        for source_filter, target_filter, middleware in list(
            self._route_middlewares
        ):
            if source_filter is not None and source_filter != effect.source_id:
                continue
            if target_filter is not None and target_filter != effect.target_id:
                continue
            try:
                result = middleware(effect)
                if inspect.isawaitable(result):
                    result = await result
            except Exception:
                log.exception("效果路由中间件失败（丢弃效果）")
                return EffectDrop(effect, "route_middleware_error")
            if isinstance(result, EffectDrop):
                return result
            if result is None:
                return None
            effect = result
        return effect

    def capabilities(self) -> dict:
        """返回当前插件能力与独占注册点的观测快照。"""
        return {
            "scheduler_rule": type(self.runtime.scheduler.rule).__name__,
            "scheduler_orders": len(self._scheduler_orders),
            "scheduler_readiness": len(self._scheduler_readiness),
            "activation_policies": self.activation_gate.count,
            "initiate_policies": self.initiate_gate.count,
            "busy_policies": self.busy_policy.count,
            "precommit_policies": self.precommit_policy.count,
            "route_middlewares": len(self._route_middlewares),
            "effect_kinds": list(self.effects.kinds()),
            "declarable_effects": list(self.effects.declarable_kinds()),
            "actions": list(self.action_registry.names()),
        }

    async def wait_idle(self) -> None:
        """等待所有已 spawn 的插件后台任务完成。"""
        while self._background_tasks:
            await asyncio.gather(
                *list(self._background_tasks), return_exceptions=True
            )

    async def close(self) -> None:
        """取消并等待所有插件后台任务，避免 Runtime 关闭后继续投递。"""
        tasks = list(self._background_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._background_tasks.clear()
