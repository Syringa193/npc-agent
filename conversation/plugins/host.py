"""表层插件宿主：runtime 持有实例，集中管理插件注册与固定相位执行。

插件注册集中在这里，执行由 runtime 在固定相位调用；graph/scheduler/role
不持有插件注册表，也不 import 本模块。所有依赖都必须由 runtime 显式注入，
宿主不创建任何静默替身。插件后台任务纳入 wait_idle，关闭时先取消并等待；
调度 ORDER/READY 撤销后恢复原有基础规则，不覆盖 runtime 的默认策略。
"""

from __future__ import annotations

import asyncio
import inspect
import itertools
import logging
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from conversation.actions import ActionRegistry
from conversation.effects import EffectRegistry
from conversation.role.agent.tools import ToolRegistry
from conversation.types import Effect, EffectDrop, EventStream

from .api import PluginAPI
from .precommit import PrecommitChain

if TYPE_CHECKING:
    from conversation.activation.binding import ActivationBindings

log = logging.getLogger(__name__)


class WorkDependencyError(RuntimeError):
    """依赖任务失败或取消时，当前派生任务不再执行。"""


@dataclass(frozen=True)
class WorkSpec:
    """派生工作的可查询元数据。

    needs 是必须先落地的任务句柄；blocks_next_turn 让 host 在下一轮 prepare
    前等待；cancel_on 是事件名（如 turn_completed/role_closed）；background
    任务不参与 wait_idle，但关闭时仍会被取消。
    """

    owner: str = ""
    needs: tuple[asyncio.Future, ...] = ()
    blocks_next_turn: bool = False
    cancel_on: str = ""
    background: bool = False
    trace_id: str = ""


@dataclass
class _WorkItem:
    """宿主内部的任务记录，只用于等待、取消与观测。"""

    task_id: str
    spec: WorkSpec
    task: asyncio.Future | None = None
    status: str = "pending"
    error: str = ""
    created_at: float = field(default_factory=time.monotonic)
    finished_at: float = 0.0


class PluginHost:
    """表层插件的注册中心与固定相位执行器。"""

    def __init__(
        self,
        *,
        events: EventStream,
        runtime: Any,
        tool_registry: ToolRegistry,
        activation: "ActivationBindings",
        precommit_policy: PrecommitChain,
        effects: EffectRegistry,
        action_registry: ActionRegistry,
    ) -> None:
        """保存 runtime 组件并初始化各类注册表。"""
        self.events = events
        self.runtime = runtime
        self.tool_registry = tool_registry
        self.activation = activation
        self.precommit_policy = precommit_policy
        self.effects = effects
        self.action_registry = action_registry
        self._route_middlewares: list[Callable] = []
        self._scheduler_orders: list[Callable] = []
        self._scheduler_readiness: list[Callable] = []
        self._scheduler_restore: Callable[[], None] | None = None
        self._work: dict[str, _WorkItem] = {}
        self._work_seq = itertools.count(1)
        self._cancel_unsubscribers: dict[str, Callable[[], None]] = {}
        self._registration_claims: dict[tuple[str, str], object] = {}
        self._registration_conflicts = 0
        self._apis: set[PluginAPI] = set()
        self._closed = False

    # -- 注册 ------------------------------------------------------------
    def register_route_middleware(
        self, middleware: Callable
    ) -> Callable[[], None]:
        """注册效果路由中间件，返回撤销函数。"""
        self._route_middlewares.append(middleware)

        def remove() -> None:
            """从中间件表中移除该条目。"""
            if middleware in self._route_middlewares:
                self._route_middlewares.remove(middleware)

        return remove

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

    def _rebuild_scheduler_rule(self) -> None:
        """按当前策略链重建组合规则；空链恢复原规则。"""
        if not self._scheduler_orders and not self._scheduler_readiness:
            if self._scheduler_restore is not None:
                restore = self._scheduler_restore
                self._scheduler_restore = None
                restore()
            return
        if self._scheduler_restore is None:
            self._scheduler_restore = (
                self.runtime.set_scheduler_plugin_components(
                    orders=self._scheduler_orders,
                    readiness=self._scheduler_readiness,
                )
            )
        else:
            self.runtime.set_scheduler_plugin_components(
                orders=self._scheduler_orders,
                readiness=self._scheduler_readiness,
            )

    # -- API -------------------------------------------------------------
    def api(self) -> PluginAPI:
        """创建一个绑定本宿主的独立插件 API。"""
        api = PluginAPI(
            events=self.events,
            views=self.runtime.plugin_views,
            tool_registry=self.tool_registry,
            activation=self.activation,
            precommit_policy=self.precommit_policy,
            effect_registry=self.effects,
            action_registry=self.action_registry,
            register_scheduler_order=self.register_scheduler_order,
            register_scheduler_readiness=self.register_scheduler_readiness,
            register_route_middleware=self.register_route_middleware,
            deliver_effect=self.runtime.deliver_effect,
            spawn=self.spawn,
            spawn_group=self.spawn_group,
            claim_registration=self._claim_registration,
        )
        self._apis.add(api)
        return api

    def _claim_registration(
        self, kind: str, name: str, owner: object
    ) -> Callable[[], None] | None:
        """同一注册点只允许一个插件 API 先占；内置件仍可被首个插件替换。"""
        key = (kind, name)
        current = self._registration_claims.get(key)
        if current is not None and current is not owner:
            self._registration_conflicts += 1
            log.warning(
                "插件注册冲突（先注册者胜）: %s:%s", kind, name
            )
            return None
        self._registration_claims[key] = owner

        def release() -> None:
            """撤销本 API 的占用，允许重载后的插件重新注册。"""
            if self._registration_claims.get(key) is owner:
                self._registration_claims.pop(key, None)

        return release

    # -- runtime 相位调用 ------------------------------------------------
    def spawn(
        self,
        awaitable: Awaitable[Any],
        *,
        spec: WorkSpec | None = None,
        owner: str = "",
        needs: Iterable[asyncio.Future] = (),
        blocks_next_turn: bool = False,
        cancel_on: str = "",
        background: bool = False,
        trace_id: str = "",
    ) -> asyncio.Future:
        """跟踪一个派生任务；可声明依赖、下一轮屏障与取消事件。"""
        if self._closed:
            if inspect.iscoroutine(awaitable):
                awaitable.close()
            elif isinstance(awaitable, asyncio.Future):
                awaitable.cancel()
            future = asyncio.get_running_loop().create_future()
            future.cancel()
            return future
        if spec is None:
            spec = WorkSpec(
                owner=owner,
                needs=tuple(needs),
                blocks_next_turn=blocks_next_turn,
                cancel_on=cancel_on,
                background=background,
                trace_id=trace_id,
            )
        if spec.cancel_on:
            self._bind_cancel_event(spec.cancel_on)
        task_id = f"work:{next(self._work_seq)}"
        item = _WorkItem(task_id=task_id, spec=spec)
        task = asyncio.ensure_future(self._run_work(item, awaitable))
        item.task = task
        self._work[task_id] = item
        task.add_done_callback(self._background_done)
        return task

    async def _run_work(
        self, item: _WorkItem, awaitable: Awaitable[Any]
    ) -> Any:
        """等待 needs 后执行任务；依赖失败时不再执行正文。"""
        needs = item.spec.needs
        if needs:
            item.status = "waiting"
            await asyncio.gather(*needs, return_exceptions=True)
            failed = next(
                (
                    need.exception()
                    for need in needs
                    if need.done()
                    and not need.cancelled()
                    and need.exception() is not None
                ),
                None,
            )
            if any(need.cancelled() for need in needs):
                raise WorkDependencyError("依赖任务已取消")
            if failed is not None:
                raise WorkDependencyError(
                    f"依赖任务失败: {failed}"
                ) from failed
        item.status = "running"
        return await awaitable

    def _bind_cancel_event(self, name: str) -> None:
        """按事件名绑定一次取消监听。"""
        if name in self._cancel_unsubscribers:
            return
        unsubscribe = self.events.on_observe(
            name,
            lambda event: self.cancel_on_event(name),
        )
        self._cancel_unsubscribers[name] = unsubscribe

    def _background_done(self, task: asyncio.Future) -> None:
        """记录任务终态，并隔离未被等待的异常。"""
        item = self._find_work(task)
        if item is None:
            return
        if task.cancelled():
            item.status = "cancelled"
        elif item.status in {"pending", "waiting", "running"}:
            exc = task.exception()
            if exc is None:
                item.status = "succeeded"
            else:
                item.status = "failed"
                item.error = str(exc)
                log.error("插件后台任务异常（已隔离）", exc_info=exc)
        item.finished_at = time.monotonic()
        self._prune_work()

    def _find_work(self, task: asyncio.Future) -> _WorkItem | None:
        """按底层 task 查找工作记录。"""
        for item in self._work.values():
            if item.task is task:
                return item
        return None

    def _prune_work(self) -> None:
        """只保留最近完成的任务记录，避免无限增长。"""
        done = [
            item
            for item in self._work.values()
            if item.task.done()
        ]
        if len(done) <= 200:
            return
        for item in sorted(done, key=lambda entry: entry.finished_at)[:-100]:
            self._work.pop(item.task_id, None)

    def cancel_on_event(self, name: str) -> list[str]:
        """取消所有声明了该 cancel_on 事件的未完成任务。"""
        canceled: list[str] = []
        for item in list(self._work.values()):
            if item.spec.cancel_on != name or item.task.done():
                continue
            item.task.cancel()
            canceled.append(item.task_id)
        return canceled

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
        """把一组任务作为一个可跟踪工作；all_settled 或 fail_fast。"""
        if strategy not in {"all_settled", "fail_fast"}:
            raise ValueError("strategy 必须是 all_settled/fail_fast")
        items = list(awaitables)
        if self._closed:
            for item in items:
                if inspect.iscoroutine(item):
                    item.close()
                elif isinstance(item, asyncio.Future):
                    item.cancel()
            future = asyncio.get_running_loop().create_future()
            future.cancel()
            return future
        tasks = [asyncio.ensure_future(item) for item in items]

        async def run_group() -> list[Any]:
            """执行组内任务；fail_fast 在首个失败时取消其余任务。"""
            try:
                return await asyncio.gather(
                    *tasks,
                    return_exceptions=strategy == "all_settled",
                )
            except BaseException:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                raise

        return self.spawn(
            run_group(),
            owner=owner,
            blocks_next_turn=blocks_next_turn,
            cancel_on=cancel_on,
            background=background,
            trace_id=trace_id,
        )

    async def wait_before_next_turn(
        self, timeout: float | None = 30.0
    ) -> bool:
        """在下一轮 prepare 前等待 blocking 派生工作；超时只记录并放行。"""
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout
        while True:
            pending = [
                item.task
                for item in self._work.values()
                if item.spec.blocks_next_turn and not item.task.done()
            ]
            if not pending:
                return True
            remaining = (
                None if deadline is None else deadline - loop.time()
            )
            if remaining is not None and remaining <= 0:
                log.warning(
                    "下一轮屏障超时，仍有 %s 个派生任务未完成",
                    len(pending),
                )
                return False
            if remaining is None:
                await asyncio.gather(
                    *pending, return_exceptions=True
                )
            else:
                # asyncio.wait 超时不取消未完成任务：blocking 工作继续跑，
                # 屏障只记录并放行，与 docstring 承诺一致。
                _, unfinished = await asyncio.wait(
                    pending, timeout=remaining
                )
                if unfinished:
                    log.warning(
                        "下一轮屏障超时，仍有 %s 个派生任务未完成",
                        len(unfinished),
                    )
                    return False

    def work_snapshot(self) -> list[dict[str, Any]]:
        """返回派生任务的只读元数据，供观测与测试。"""
        return [
            {
                "task_id": item.task_id,
                "status": item.status,
                "owner": item.spec.owner,
                "blocks_next_turn": item.spec.blocks_next_turn,
                "cancel_on": item.spec.cancel_on,
                "background": item.spec.background,
                "trace_id": item.spec.trace_id,
                "error": item.error,
                "needs": len(item.spec.needs),
            }
            for item in self._work.values()
        ]

    async def route(self, effect: Effect) -> Effect | EffectDrop | None:
        """按注册顺序应用路由中间件；EffectDrop/None 表示丢弃。"""
        for middleware in list(self._route_middlewares):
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
            if not isinstance(result, Effect):
                log.error(
                    "效果路由中间件返回非法值（丢弃效果）: %s",
                    type(result).__name__,
                )
                return EffectDrop(effect, "route_middleware_invalid")
            effect = result
        return effect

    def capabilities(self) -> dict:
        """返回当前插件能力与独占注册点的观测快照。"""
        return {
            "scheduler_rule": self.runtime.scheduler_snapshot()["rule"],
            "scheduler_orders": len(self._scheduler_orders),
            "scheduler_readiness": len(self._scheduler_readiness),
            "activation_policies": self.activation.global_policy_count,
            "default_activation": self.activation.has_default_strategy,
            "role_activation_overrides": self.activation.role_override_count,
            "precommit_policies": self.precommit_policy.count,
            "route_middlewares": len(self._route_middlewares),
            "effect_kinds": list(self.effects.kinds()),
            "declarable_effects": list(self.effects.declarable_kinds()),
            "actions": list(self.action_registry.names()),
            "work_pending": sum(
                1
                for item in self._work.values()
                if item.task is not None and not item.task.done()
            ),
            "work_background": sum(
                1
                for item in self._work.values()
                if item.spec.background
                and item.task is not None
                and not item.task.done()
            ),
            "registration_conflicts": self._registration_conflicts,
        }

    async def wait_idle(self) -> None:
        """等待非 background 派生任务完成；background 只在关闭时取消。"""
        while True:
            pending = [
                item.task
                for item in self._work.values()
                if not item.spec.background
                and item.task is not None
                and not item.task.done()
            ]
            if not pending:
                return
            await asyncio.gather(*pending, return_exceptions=True)

    async def close(self) -> None:
        """取消并等待所有派生任务与取消监听，避免 Runtime 关闭后继续投递。"""
        if self._closed:
            return
        self._closed = True
        tasks = [
            item.task
            for item in self._work.values()
            if item.task is not None and not item.task.done()
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for unsubscribe in self._cancel_unsubscribers.values():
            unsubscribe()
        self._cancel_unsubscribers.clear()
        for api in list(self._apis):
            api.close()
        self._apis.clear()
        self._work.clear()
