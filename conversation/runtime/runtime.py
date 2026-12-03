"""对话层 runtime：唯一门面（event = 方法调用）与跨域协调者。

外部只通过 runtime.py 的方法交互：
- 结构类 event 直接改 runtime 自身（topology/scheduler/plugins）；
- 节点类 event 统一生成 Effect 交给目标 RoleRuntime（Effect 是外部输入与
  节点之间改状态的唯一合同；角色不能把 effect 指向自己）。

graph 提供全局关系与可选路由/传播；scheduler 只发放执行许可；role 只提供持久领域。
核心内置 effect kind 只有 perceive / cancel；语义 kind 由插件注册。
没有 flow/epoch/barrier 时序机；因果顺序由插件组合实现。
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import itertools
import json
import logging
from collections.abc import Callable, Iterable
from typing import Any

from conversation.actions import ActionRegistry
from conversation.activation import (
    ActivationBindings,
    install_activation as install_default_activation,
)
from conversation.effects import EffectRegistry
from conversation.graph import Graph
from conversation.plugins.host import PluginHost
from conversation.plugins.precommit import PrecommitChain
from conversation.role.agent.tools import ToolRegistry
from conversation.role.manager import RoleManager
from conversation.role.protocols import StoreProtocol
from conversation.role.types import (
    HistoryEntry,
    Record,
    RoleCard,
    RoleView,
    RoleViewOptions,
    TurnProduct,
    TurnToken,
    to_jsonable,
)
from conversation.scheduler import (
    Scheduler,
    SchedulerOrder,
    SchedulerReadiness,
    install_aging,
    install_causal,
    install_priority,
    install_serial,
)
from conversation.scheduler.causal import CausalPolicy
from conversation.turn_events import (
    CancelRequested,
    CompensationNeeded,
    EffectDelivered,
    EffectDropped,
    InboundEventDropped,
    RoleClosed,
    RoleOpened,
    TurnAborted,
    TurnCompleted,
    TurnSettled,
)
from conversation.types import (
    Activation,
    ActivationStrategy,
    Effect,
    EffectDrop,
    EffectReceipt,
    EffectResult,
    EffectTarget,
    EventStream,
    GameResponse,
    InboundDrop,
    OutputSink,
    RuntimeResolution,
    TurnResult,
    effect_turn_id,
    internal_cancel,
)

from .output import OutputGateway
from .role_runtime import RoleRuntime
from .views import (
    PluginGameView,
    PluginRecords,
    PluginViews,
    RoleRuntimeViews,
    RoleViews,
    SchedulerView,
    TopologyView,
    read_role_game_view,
)

log = logging.getLogger(__name__)


class SingleRuntime:
    """单角色对话门面，装配角色、调度、拓扑与插件并协调回合。

    只通过 RoleManager 访问角色，所有跨角色影响都走 deliver_effect；本类拥有
    结构事件与节点事件门面，extension 可继承替换骨架而不修改核心实现。
    """

    _role_runtime_class: type[RoleRuntime] = RoleRuntime

    def __init__(
        self,
        *,
        output_sink: OutputSink,
        events: EventStream,
        records: StoreProtocol,
        roles: RoleManager,
        effects: EffectRegistry,
        action_registry: ActionRegistry,
        tool_registry: ToolRegistry,
        game_input: Any = None,
        max_concurrent_turns: int = 4,
        stream_say: bool = False,
        inbound_gate: Callable | None = None,
        inbound_middleware: Callable | None = None,
    ) -> None:
        """装配调度、输出、闸门、插件宿主与只读视图，并接入入站边界。"""
        self._game_input = game_input
        self._inbound_gate = inbound_gate
        self._inbound_middleware = inbound_middleware
        self._stream_say = bool(stream_say)
        self.events = events
        self.records = records
        self.effects = effects
        self._action_registry = action_registry
        self.roles = roles
        self._graph = Graph(events)
        self._turn_unsubscribers = [
            events.on_event(TurnCompleted, self._on_turn_completed),
            events.on_event(TurnAborted, self._on_turn_aborted),
            events.on_event(TurnSettled, self._on_turn_settled),
        ]
        self._max_concurrent_turns = max(1, int(max_concurrent_turns))
        self._scheduler = self._create_scheduler()
        self._activation = ActivationBindings()
        self._precommit_policy = PrecommitChain()
        self._output_gateway = self._create_output_gateway(output_sink)
        self._runtimes: dict[str, RoleRuntime] = {}
        self._seq = itertools.count(1)
        self._inbound_handlers: dict[type, Callable] = {}
        self._closed = False

        self.plugin_views = PluginViews(
            roles=RoleViews(self.roles),
            topology=TopologyView(self._graph),
            runtimes=RoleRuntimeViews(self),
            scheduler=SchedulerView(self._scheduler),
            game=PluginGameView(self._game_input),
            records=PluginRecords(records),
        )
        self.plugins = PluginHost(
            events=events,
            runtime=self,
            tool_registry=tool_registry,
            activation=self._activation,
            precommit_policy=self._precommit_policy,
            effects=self.effects,
            action_registry=action_registry,
        )
        self._install_core_effects()

    # -- 可继承的工厂钩子 --------------------------------------------------
    def _create_scheduler(self) -> Scheduler:
        """创建调度器；扩展可替换队列/规则/槽位实现。"""
        return Scheduler(
            self.events, max_concurrent_turns=self._max_concurrent_turns
        )

    def _create_output_gateway(self, output_sink: OutputSink) -> OutputGateway:
        """创建输出网关；扩展可替换交付/补偿策略。"""
        return OutputGateway(
            events=self.events,
            output_sink=output_sink,
            records=self.records,
        )

    # -- 回合协调（供 Turn 调用） ------------------------------------------
    def resolve_turn_product(self, product: TurnProduct) -> RuntimeResolution:
        """在提交前解析 Runtime 命令规格，失败则不写 Role。"""
        commands = product.runtime
        if commands.say is not None and not isinstance(commands.say, str):
            raise TypeError("RuntimeCommands.say 必须是字符串或 None")
        actions = tuple(
            self._action_registry.parse(item) for item in commands.actions
        )
        effects = []
        for item in commands.effects:
            if not isinstance(item, dict) or not isinstance(item.get("kind"), str):
                raise TypeError("效果规格必须是带 kind 的对象")
            effects.append(self.effects.parse_declarable(item["kind"], item))
        return RuntimeResolution(
            product=product,
            response=GameResponse(say=commands.say, actions=list(actions)),
            effects=tuple(effects),
        )

    def enrich_trigger(self, role_id: str, trigger: dict) -> dict:
        """把本回合可用的动作、效果与游戏视图作为开放文本挂到 trigger。

        Role 只消费 trigger 文本，不解析动作/效果注册表，也不接收 GameView。
        游戏视图仍由 GameAdapter 按角色可见性构造，这里只做 JSON 投影。
        """
        payload = copy.deepcopy(trigger)
        payload["actions"] = self._action_registry.schemas()
        payload["effects"] = self.effects.schemas()
        view = read_role_game_view(self._game_input, role_id)
        if view is not None:
            payload["game_view"] = copy.deepcopy(view.data)
        return payload

    # -- 核心内置 effect handler -----------------------------------------
    def _install_core_effects(self) -> None:
        """注册核心内置 kind：perceive / cancel。"""
        self.effects.register(
            "perceive", self._effect_perceive, "记录感知观察（先记录后排队）"
        )
        self.effects.register("cancel", self._effect_cancel, "取消节点当前工作")

    @staticmethod
    def _effect_perceive(node: EffectTarget, effect: Effect) -> EffectResult:
        """记录开放观察并返回是否请求开工。"""
        node.record_observation(
            HistoryEntry(
                "observation",
                dict(effect.data),
                source_id=effect.source_id,
                message_role=effect.message_role,
                turn_id=effect_turn_id(effect),
            )
        )
        return EffectResult(
            effect.activation is not Activation.NEVER, "recorded"
        )

    @staticmethod
    async def _effect_cancel(node: EffectTarget, effect: Effect) -> EffectResult:
        """取消节点在途（提交前）与排队工作。"""
        canceled = await node.cancel(effect.reason or "canceled")
        return EffectResult(False, "canceled", tuple(canceled))

    # -- 生命周期：开关角色 ----------------------------------------------
    def _create_role_runtime(self, role_id: str) -> RoleRuntime:
        """按 `_role_runtime_class` 为角色创建节点动态外壳。"""
        return self._role_runtime_class(
            role_id,
            roles=self.roles,
            runtime=self,
            events=self.events,
            activation=self._activation.for_role(role_id),
            scheduler=self._scheduler,
            precommit_policy=self._precommit_policy,
            effect_registry=self.effects,
        )

    async def open_role(
        self,
        card: RoleCard,
        *,
        configs: dict[str, Any] | None = None,
    ) -> RoleView:
        """打开角色，建立运行时与拓扑成员；重复打开保持原节点。"""
        if self._closed:
            raise RuntimeError("SingleRuntime 已关闭")
        role_id = card.id
        view = self.roles.open(card, configs=configs)
        self._graph.add_member(role_id)
        if self.get_role_runtime(role_id) is None:
            self._runtimes[role_id] = self._create_role_runtime(role_id)
            await self.events.emit(RoleOpened(role_id))
        return view

    async def close_role(
        self,
        role_id: str,
        reason: str = "",
        *,
        drain: bool = True,
        drain_timeout: float | None = 30.0,
    ) -> None:
        """先禁止新输入并收尾工作，归档成功后才拆除节点与拓扑。

        默认 drain：让活跃 Turn 完成提交/交付，超时后才强制取消。全局 runtime
        关闭可以显式 `drain=False`，避免单个模型请求拖慢整体退出。
        """
        role_runtime = self.get_role_runtime(role_id)
        committed_turn = None
        if role_runtime is not None:
            previous_last = role_runtime.last_turn
            active = role_runtime.active_turn
            if drain:
                await role_runtime.drain("role_closed", drain_timeout)
                await role_runtime.wait_idle()
            else:
                role_runtime.enabled = False
                await self._cancel_node(role_id, "role_closed")
            settled = role_runtime.last_turn
            if active is not None and active.committed:
                committed_turn = active
            elif (
                settled is not None
                and settled is not previous_last
                and settled.committed
            ):
                committed_turn = settled
        try:
            closed = self.roles.close(role_id)
        except Exception:
            if role_runtime is not None:
                role_runtime.enabled = True
            raise
        self._graph.remove_member(role_id)
        self._runtimes.pop(role_id, None)
        if role_runtime is not None or closed:
            self._activation.clear_role_strategy(role_id)
        if committed_turn is not None:
            await self.events.emit(
                CompensationNeeded(
                    role_id=role_id,
                    turn_id=committed_turn.token.turn_id,
                    kind="close_postcommit",
                    reason=reason,
                )
            )
        if role_runtime is not None or closed:
            await self.events.emit(RoleClosed(role_id, reason))

    async def close(self, reason: str = "runtime_closed") -> None:
        """关闭全部角色与调度器；单个角色归档失败不阻止其余清理。"""
        if self._closed:
            return
        self._closed = True
        for unsubscribe in self._turn_unsubscribers:
            unsubscribe()
        self._turn_unsubscribers.clear()
        try:
            await self.plugins.close()
            for role_id in list(self._runtimes):
                try:
                    await self.close_role(role_id, reason, drain=False)
                except Exception:
                    log.exception("[%s] 关闭角色失败", role_id)
        finally:
            self._activation.close()
            await self._scheduler.close()

    async def _cancel_node(self, role_id: str, reason: str) -> None:
        """生命周期取消：走节点 effect 入口并等待静默；不经过路由中间件。"""
        role_runtime = self.get_role_runtime(role_id)
        if role_runtime is None:
            return
        await role_runtime.receive_effect(internal_cancel(role_id, reason))
        await role_runtime.wait_idle()

    # -- 结构类 event：直接改 runtime 自身 --------------------------------
    async def update_edge(
        self,
        source_id: str,
        target_id: str,
        config: dict | None = None,
        reason: str = "",
    ) -> None:
        """增删一条纯通道边；config=None 表示删除，否则交给插件解释。"""
        await self._graph.update_edge(source_id, target_id, config, reason)

    def _on_turn_completed(self, event: TurnCompleted) -> None:
        """把已提交回合交给 Graph 做逐边传播。"""
        self._graph.transmit_turn(event)

    def _on_turn_aborted(self, event: TurnAborted) -> None:
        """中止回合不再保留定向受众。"""
        self._graph.finish_turn(event.turn_id)

    def _on_turn_settled(self, event: TurnSettled) -> None:
        """无待传播任务时清理该回合的定向受众。"""
        self._graph.finish_turn(event.turn_id)

    def install_graph(
        self,
        api: Any,
        *,
        permissions: dict[tuple[str, str], dict] | None = None,
        audience: bool = True,
        enforce_permissions: bool = False,
        propagation: bool = True,
    ) -> None:
        """安装 graph 的通道路由与 speech 传播。"""
        self._graph.install(
            api,
            permissions=permissions,
            audience=audience,
            enforce_permissions=enforce_permissions,
            propagation=propagation,
        )

    def enable_channel_permissions(
        self, permissions: dict[tuple[str, str], dict] | None = None
    ) -> None:
        """在已安装的通道路由上启用或替换权限表。"""
        self._graph.enable_permissions(permissions)

    def direct_speech(self, turn_id: str, targets: Any) -> None:
        """标记一个回合的定向受众。"""
        self._graph.direct(turn_id, targets)

    def clear_direct_speech(self, turn_id: str) -> None:
        """清除一个回合的定向受众。"""
        self._graph.clear_direct(turn_id)

    def set_channel_permission(
        self, source_id: str, target_id: str, data: dict | None
    ) -> None:
        """设置一条通道权限。"""
        self._graph.set_permission(source_id, target_id, data)

    def remove_channel_permission(
        self, source_id: str, target_id: str
    ) -> None:
        """删除一条通道权限。"""
        self._graph.remove_permission(source_id, target_id)

    def routing_snapshot(self) -> dict:
        """返回通道路由的只读快照。"""
        return self._graph.routing_snapshot()

    def install_activation(
        self, api: Any, strategy: ActivationStrategy | None = None
    ) -> None:
        """安装角色默认激活策略。"""
        install_default_activation(api, strategy=strategy)

    def set_default_activation_strategy(
        self, strategy: ActivationStrategy | None
    ) -> ActivationStrategy | None:
        """设置未覆盖角色使用的默认激活策略，返回旧策略。"""
        return self._activation.set_default_strategy(strategy)

    def set_role_activation_strategy(
        self, role_id: str, strategy: ActivationStrategy | None
    ) -> ActivationStrategy | None:
        """为单个角色绑定激活策略；None 清除覆盖。"""
        return self._activation.set_role_strategy(role_id, strategy)

    def install_causal(self, api: Any) -> None:
        """安装因果调度与环防护组件。"""
        install_causal(api)

    def install_priority(self, api: Any) -> None:
        """安装固定优先级调度组件。"""
        install_priority(api)

    def install_aging(
        self,
        api: Any,
        *,
        aging_seconds: float = 30.0,
        max_boost: int = 100,
    ) -> None:
        """安装按等待时间增长的优先级调度组件。"""
        install_aging(
            api, aging_seconds=aging_seconds, max_boost=max_boost
        )

    def install_serial(self, api: Any) -> None:
        """安装全局单飞就绪组件。"""
        install_serial(api)

    def attach_causal(self, policy: CausalPolicy) -> None:
        """把已有因果策略绑定到调度器与事件流。"""
        policy.attach(self._scheduler, self.events)

    def set_scheduler_base_components(
        self,
        *,
        orders: Iterable[SchedulerOrder] = (),
        readiness: Iterable[SchedulerReadiness] = (),
    ) -> None:
        """用 ORDER/READY 组件替换调度器基础规则。"""
        self._scheduler.set_base_components(
            orders=orders, readiness=readiness
        )

    def set_scheduler_plugin_components(
        self,
        *,
        orders: Iterable[SchedulerOrder] = (),
        readiness: Iterable[SchedulerReadiness] = (),
    ) -> Callable[[], None]:
        """叠加插件 ORDER/READY 组件，返回恢复句柄。"""
        return self._scheduler.set_plugin_components(
            orders=orders, readiness=readiness
        )

    def scheduler_snapshot(self) -> dict:
        """返回调度器的只读快照。"""
        return self._scheduler.snapshot()

    def register_inbound_handler(
        self, event_type: type, handler: Callable
    ) -> Callable[[], None]:
        """注册自定义入站信号处理器，返回撤销函数。"""
        previous = self._inbound_handlers.get(event_type)
        self._inbound_handlers[event_type] = handler

        def remove() -> None:
            """撤销本次注册并恢复旧处理器。"""
            if self._inbound_handlers.get(event_type) is handler:
                if previous is None:
                    self._inbound_handlers.pop(event_type, None)
                else:
                    self._inbound_handlers[event_type] = previous

        return remove

    # -- 节点类 event：生成 Effect 交给目标节点 --------------------------
    async def _route_effect(self, effect: Effect) -> Effect | EffectDrop | None:
        """投递前路由；默认走插件中间件，丢弃决定终止本次投递。"""
        return await self.plugins.route(effect)

    def _append_record(self, kind: str, data: dict[str, Any]) -> None:
        """尽力记录执行事实，记录失败不改变对话机制。"""
        try:
            self.records.append(kind, to_jsonable(data))
        except Exception:
            log.exception(
                "[%s] 执行记录失败: %s", data.get("role_id", "session"), kind
            )

    def _record_effect(
        self, kind: str, effect: Effect, **extra: Any
    ) -> None:
        """记录效果路由或处理事实。"""
        self._append_record(
            kind,
            {
                "role_id": effect.target_id,
                "source_id": effect.source_id,
                "target_id": effect.target_id,
                "effect_kind": effect.kind,
                "turn_id": effect_turn_id(effect),
                "effect": {
                    "data": copy.deepcopy(effect.data),
                    "message_role": effect.message_role,
                    "activation": effect.activation.value,
                    "reason": effect.reason,
                    "meta": copy.deepcopy(effect.meta),
                },
                **extra,
            },
        )

    async def deliver_effect(
        self, effect: Effect, *, wait: bool = True
    ) -> EffectReceipt:
        """唯一投递路径，支持路由钩子、自目标拒绝与可选结果等待。

        路由前后都拒绝 source==target；accepted 只表示 handler 受理，不保证激活
        或完成。Turn 内用 wait=False 只取回执，外部 perceive 才等待结果。
        """
        if self._closed:
            return await self._drop_effect(effect, "runtime_closed")
        if effect.source_id and effect.source_id == effect.target_id:
            return await self._drop_effect(effect, "self_target")
        routed = await self._route_effect(effect)
        if isinstance(routed, EffectDrop):
            return await self._drop_effect(routed.effect, routed.reason)
        if routed is None:
            return await self._drop_effect(effect, "route_drop")
        if routed.source_id and routed.source_id == routed.target_id:
            return await self._drop_effect(routed, "self_target")
        target = self.get_role_runtime(routed.target_id)
        if target is None or not target.enabled:
            reason = (
                "unknown_target" if target is None else "target_disabled"
            )
            return await self._drop_effect(routed, reason)
        self._record_effect("effect_sent", routed)
        await self.events.emit(
            EffectDelivered(
                routed.source_id,
                routed.target_id,
                routed.kind,
                effect_turn_id(routed),
            )
        )
        receipt = await target.receive_effect(routed, wait=wait)
        self._record_effect(
            "effect_result",
            routed,
            accepted=receipt.accepted,
            reason=receipt.reason,
        )
        return receipt

    async def _drop_effect(self, effect: Effect, reason: str) -> EffectReceipt:
        """记录并广播一次带原因的效果丢弃。"""
        self._record_effect("effect_dropped", effect, reason=reason)
        await self.events.emit(
            EffectDropped(
                effect.source_id,
                effect.target_id,
                effect.kind,
                reason,
            )
        )
        return EffectReceipt(False, reason)

    async def _submit_effect(
        self, effect: Effect, *, inbound_checked: bool = False
    ) -> EffectReceipt:
        """记录外部效果，按需过入站边界闸门，再投递到目标节点。"""
        self._append_record(
            "input_received",
            {
                "target_id": effect.target_id,
                "source_id": effect.source_id,
                "data": copy.deepcopy(effect.data),
                "message_role": effect.message_role,
                "activation": effect.activation.value,
                "meta": copy.deepcopy(effect.meta),
            },
        )
        if (
            not inbound_checked
            and self._inbound_gate is not None
            and not await self._inbound_gate(effect)
        ):
            await self._drop_inbound(effect, "inbound_gate_rejected")
            return EffectReceipt(False, "inbound_gate_rejected")
        return await self.deliver_effect(effect)

    async def perceive_role(
        self,
        role_id: str,
        payload: dict | None = None,
        *,
        source_id: str | None = None,
        message_role: str = "system",
        activation: Activation = Activation.AUTO,
        meta: dict | None = None,
    ) -> TurnResult | None:
        """把开放感知载荷构造为 perceive effect 并交给目标节点。"""
        effect = Effect(
            source_id=source_id or "",
            target_id=role_id,
            kind="perceive",
            data=dict(payload or {}),
            message_role=message_role,
            activation=activation,
            meta=dict(meta or {}),
        )
        receipt = await self._submit_effect(effect)
        return receipt.turn_result

    async def cancel_role(
        self, role_id: str, reason: str = "canceled"
    ) -> None:
        """立即取消目标节点的在途（提交前）与排队工作。"""
        await self.events.emit(CancelRequested(role_id, reason))
        await self.deliver_effect(internal_cancel(role_id, reason))

    def update_role_card(self, role_id: str, updates: dict) -> tuple[str, ...] | None:
        """通过目标节点的卡更新入口提交管理性更新。

        活跃 Turn 期间由 RoleRuntime 暂缓到 settle 后应用，关闭中的节点拒绝更新；
        不能直接调用 RoleManager.apply，否则会绕过节点同步与卡更新顺序。
        """
        node = self.get_role_runtime(role_id)
        if node is None:
            return None
        return node.update_card(updates)

    # -- 外部输入 --------------------------------------------------------
    @staticmethod
    def _event_text(event: object) -> str:
        """为观测事件渲染开放数据的可读文本。"""
        if isinstance(event, Effect):
            return json.dumps(
                event.data, ensure_ascii=False, sort_keys=True, default=str
            )
        return str(event)

    async def _drop_inbound(self, event: object, reason: str) -> None:
        """记录并广播一次入站丢弃；中间件与闸门共用同一事实形状。"""
        target_id = event.target_id if isinstance(event, Effect) else ""
        text = self._event_text(event)
        self._append_record(
            "input_dropped",
            {"target_id": target_id, "reason": reason, "text": text},
        )
        await self.events.emit(InboundEventDropped(target_id, reason, text))

    async def submit(self, event: object) -> TurnResult | None:
        """提交单个外部信号；Effect 是节点操作的唯一外部合同。"""
        results = await self.submit_batch([event])
        return results[0] if results else None

    async def submit_batch(self, events: list[object]) -> list[TurnResult | None]:
        """提交一批外部信号；Effect 先过边界，再并行投递给节点。"""
        events = list(events)
        results: list[TurnResult | None] = [None] * len(events)
        pending: list[tuple[int, Effect]] = []
        for index, event in enumerate(events):
            if self._inbound_middleware is not None:
                routed = await self._inbound_middleware(event)
                if isinstance(routed, EffectDrop):
                    event = routed.effect
                    reason = routed.reason
                elif isinstance(routed, InboundDrop):
                    event = routed.event
                    reason = routed.reason
                else:
                    event = routed
                    reason = ""
                if reason:
                    await self._drop_inbound(event, reason)
                    continue
            if self._inbound_gate is not None and not await self._inbound_gate(event):
                await self._drop_inbound(event, "inbound_gate_rejected")
                continue
            handler = self._inbound_handlers.get(type(event))
            if handler is not None:
                result = handler(event)
                if inspect.isawaitable(result):
                    result = await result
                results[index] = result
                continue
            if isinstance(event, Effect):
                pending.append((index, event))
                continue
            raise TypeError(f"未知入站信号: {event!r}")
        if pending:
            outcomes = await asyncio.gather(
                *(
                    self._submit_effect(event, inbound_checked=True)
                    for _, event in pending
                )
            )
            for (index, _), outcome in zip(pending, outcomes):
                results[index] = outcome.turn_result
        return results

    # -- 只读查询 --------------------------------------------------------
    def get_role_runtime(self, role_id: str) -> RoleRuntime | None:
        """按 id 取角色运行时。"""
        return self._runtimes.get(role_id)

    def list_role_runtimes(self) -> list[RoleRuntime]:
        """返回全部角色运行时。"""
        return list(self._runtimes.values())

    def get_role_view(self, role_id: str) -> RoleView | None:
        """返回角色只读视图。"""
        return self.roles.view(role_id)

    def get_role_history(
        self, role_id: str, limit: int | None = None
    ) -> tuple[HistoryEntry, ...] | None:
        """返回角色历史快照。"""
        view = self.roles.view(
            role_id,
            RoleViewOptions(include_history=True, history_limit=limit),
        )
        return view.history if view is not None else None

    def list_role_ids(self) -> tuple[str, ...]:
        """返回已打开角色 id。"""
        return self.roles.ids()

    def get_role_records(self, role_id: str) -> list[Record]:
        """读取角色权威记录流。"""
        return self.roles.records(role_id)

    # -- 令牌与序号 ------------------------------------------------------
    def _next_seq(self) -> int:
        """全局生成序号；只做观测戳与稳定排序，无因果语义。"""
        return next(self._seq)

    def new_turn_token(self, role_id: str, generation: int) -> TurnToken:
        """创建下一个回合令牌（generation 只淘汰本节点旧回合）。"""
        seq = self._next_seq()
        return TurnToken(
            turn_id=f"{role_id}:{seq}",
            role_id=role_id,
            turn_seq=seq,
            generation=generation,
        )

    # -- 收敛与观测 ------------------------------------------------------
    async def wait_idle(self) -> None:
        """等待运行中回合清空；被就绪规则持留的票不算忙。"""
        while True:
            # 让已创建的 _execute 先完成入队，避免发票后尚未 schedule 时误判空闲。
            await asyncio.sleep(0)
            await self.plugins.wait_idle()
            runtimes = self.list_role_runtimes()
            running = [r for r in runtimes if r.current_token is not None]
            if running:
                await asyncio.gather(
                    *(role_runtime._wait_running() for role_runtime in running),
                    return_exceptions=True,
                )
            if (
                not any(r.current_token is not None for r in runtimes)
                and not any(r.pending is not None for r in runtimes)
                and self._scheduler.idle
            ):
                return

    def snapshot(self) -> dict:
        """返回 runtime 的可观测快照。"""
        return {
            "graph": self._graph.snapshot(),
            "runtimes": {
                role_runtime.id: role_runtime.snapshot()
                for role_runtime in self.list_role_runtimes()
            },
            "scheduler": self._scheduler.snapshot(),
        }
