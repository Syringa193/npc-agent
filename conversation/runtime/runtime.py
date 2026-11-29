"""对话层 runtime：唯一门面（event = 方法调用）与跨域协调者。

外部只通过 runtime.py 的方法交互：
- 结构类 event 直接改 runtime 自身（topology/scheduler/plugins）；
- 节点类 event 生成 Effect 交给目标 RoleRuntime（effect 是角色间改节点的
  唯一途径，且不能指向自己）。

graph 只提供静态关系；scheduler 只发放执行许可；role 只提供持久领域。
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
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from conversation.actions import ActionRegistry
from conversation.graph.edges import Edge
from conversation.graph.topology import GraphTopology
from conversation.plugins.policy_chains import (
    BusyPolicyChain,
    GateChain,
    PrecommitChain,
)
from conversation.plugins.host import PluginHost
from conversation.runtime.views import ReadOnlyRoleRuntimes, RoleViews
from conversation.tool_registry import ToolRegistry
from conversation.role.manager import RoleManager
from conversation.role.recording import to_jsonable
from conversation.role.types import (
    HistoryEntry,
    Record,
    RecordStore,
    RoleCard,
    RoleView,
    TurnToken,
    TurnProduct,
)
from conversation.runtime.output import OutputGateway, OutputSink, ResolvedTurnProduct
from conversation.runtime.role_runtime import RoleRuntime
from conversation.runtime.views import (
    PluginGameView,
    PluginRecords,
    PluginViews,
    SchedulerView,
    TopologyView,
)
from conversation.scheduler import Scheduler, SchedulerRule
from conversation.turn_events import (
    CancelRequested,
    CompensationNeeded,
    EdgeChanged,
    EffectDelivered,
    EffectDropped,
    EventDropped,
    RoleClosed,
    RoleOpened,
    StateUpdated,
)
from conversation.effects import EffectRegistry
from conversation.event_stream import EventStream
from conversation.types import (
    Activation,
    Effect,
    EffectDrop,
    EffectReceipt,
    EffectResult,
    EffectTarget,
    GameResponse,
    InboundDrop,
    PerceivedEvent,
    StateUpdate,
    TurnResult,
)

if TYPE_CHECKING:
    from conversation.role.types import RoleUpdateRegistry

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
        records: RecordStore,
        roles: RoleManager,
        effects: EffectRegistry,
        action_registry: ActionRegistry,
        role_updates: RoleUpdateRegistry,
        tool_registry: ToolRegistry,
        game_input: Any = None,
        state_update_handler: Callable[[dict], None] | None = None,
        topology: GraphTopology | None = None,
        max_concurrent_turns: int = 4,
        inbound_gate: Callable | None = None,
        inbound_middleware: Callable | None = None,
    ) -> None:
        """装配调度、输出、闸门、插件宿主与只读视图，并接入入站边界。"""
        self._game_input = game_input
        self._state_update_handler = state_update_handler
        self._inbound_gate = inbound_gate
        self._inbound_middleware = inbound_middleware
        self.events = events
        self.records = records
        self.effects = effects
        self._action_registry = action_registry
        self.roles = roles
        self._topology = topology or GraphTopology()
        self._max_concurrent_turns = max(1, int(max_concurrent_turns))
        self.scheduler = self._create_scheduler()
        self._activation_gate = GateChain()
        self._busy_policy = BusyPolicyChain()
        self._precommit_policy = PrecommitChain()
        self._output_gateway = self._create_output_gateway(output_sink)
        self._runtimes: dict[str, RoleRuntime] = {}
        self._seq = itertools.count(1)
        self._inbound_handlers: dict[type, Callable] = {}
        self._closed = False

        self.plugin_views = PluginViews(
            roles=RoleViews(self.roles),
            topology=TopologyView(self._topology),
            runtimes=ReadOnlyRoleRuntimes(self),
            scheduler=SchedulerView(self.scheduler),
            game=PluginGameView(self._game_input),
            events=events,
            records=PluginRecords(records),
        )
        self.plugins = PluginHost(
            events=events,
            runtime=self,
            tool_registry=tool_registry,
            activation_gate=self._activation_gate,
            busy_policy=self._busy_policy,
            precommit_policy=self._precommit_policy,
            effects=self.effects,
            action_registry=action_registry,
            role_updates=role_updates,
        )
        self._install_core_effects()

    # -- 可继承的工厂与决策钩子 -------------------------------------------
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

    def resolve_turn_product(self, product: TurnProduct) -> ResolvedTurnProduct:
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
        return ResolvedTurnProduct(
            product=product,
            response=GameResponse(say=commands.say, actions=list(actions)),
            effects=tuple(effects),
        )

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
                turn_id=str(
                    effect.meta.get("turn_id", effect.meta.get("origin_turn_id", ""))
                ),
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
            activation_gate=self._activation_gate,
            busy_policy=self._busy_policy,
            precommit_policy=self._precommit_policy,
            effect_registry=self.effects,
        )

    async def open_role(self, card: RoleCard) -> RoleView:
        """打开角色，建立运行时与拓扑成员；重复打开保持原节点。"""
        if self._closed:
            raise RuntimeError("SingleRuntime 已关闭")
        role_id = card.id
        view = self.roles.open(card)
        self._topology.add_member(role_id)
        if self.get_role_runtime(role_id) is None:
            self._runtimes[role_id] = self._create_role_runtime(role_id)
            await self.events.emit(RoleOpened(role_id))
        return view

    async def close_role(self, role_id: str, reason: str = "") -> None:
        """先禁止新输入并取消工作，归档成功后才拆除节点与拓扑。"""
        role_runtime = self.get_role_runtime(role_id)
        committed_turn = None
        if role_runtime is not None:
            previous_last = role_runtime.last_turn
            active = role_runtime.active_turn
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
        self._topology.remove_member(role_id)
        self._runtimes.pop(role_id, None)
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
        try:
            await self.plugins.close()
            for role_id in list(self._runtimes):
                try:
                    await self.close_role(role_id, reason)
                except Exception:
                    log.exception("[%s] 关闭角色失败", role_id)
        finally:
            await self.scheduler.close()

    async def _cancel_node(self, role_id: str, reason: str) -> None:
        """生命周期取消：走节点 effect 入口并等待静默；不经过路由中间件。"""
        role_runtime = self.get_role_runtime(role_id)
        if role_runtime is None:
            return
        await role_runtime.receive_effect(
            Effect(
                source_id="",
                target_id=role_id,
                kind="cancel",
                reason=reason,
                meta={"runtime_internal": True},
            )
        )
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
        if config is None:
            self._topology.edges.remove_edge(source_id, target_id)
        else:
            self._topology.edges.add_edge(Edge(source_id, target_id))
        await self.events.emit(
            EdgeChanged(source_id, target_id, config, reason)
        )

    def set_scheduler_rule(
        self, rule: SchedulerRule | None
    ) -> Callable[[], None]:
        """替换调度规则（ORDER + READY），返回恢复句柄。"""
        return self.scheduler.set_rule(rule)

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
            log.exception("[%s] 执行记录失败: %s", data.get("role_id", "session"), kind)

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
                "turn_id": str(
                    effect.meta.get("turn_id", effect.meta.get("origin_turn_id", ""))
                ),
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
            self._record_effect("effect_dropped", effect, reason="runtime_closed")
            await self.events.emit(
                EffectDropped(
                    effect.source_id,
                    effect.target_id,
                    effect.kind,
                    "runtime_closed",
                )
            )
            return EffectReceipt(effect, False, "runtime_closed")
        if effect.source_id and effect.source_id == effect.target_id:
            self._record_effect("effect_dropped", effect, reason="self_target")
            await self.events.emit(
                EffectDropped(
                    effect.source_id,
                    effect.target_id,
                    effect.kind,
                    "self_target",
                )
            )
            return EffectReceipt(effect, False, "self_target")
        routed = await self._route_effect(effect)
        if isinstance(routed, EffectDrop):
            self._record_effect("effect_dropped", routed.effect, reason=routed.reason)
            await self.events.emit(
                EffectDropped(
                    routed.effect.source_id,
                    routed.effect.target_id,
                    routed.effect.kind,
                    routed.reason,
                )
            )
            return EffectReceipt(routed.effect, False, routed.reason)
        if routed is None:
            self._record_effect("effect_dropped", effect, reason="route_drop")
            await self.events.emit(
                EffectDropped(
                    effect.source_id, effect.target_id, effect.kind, "route_drop"
                )
            )
            return EffectReceipt(effect, False, "route_drop")
        if routed.source_id and routed.source_id == routed.target_id:
            self._record_effect("effect_dropped", routed, reason="self_target")
            await self.events.emit(
                EffectDropped(
                    routed.source_id,
                    routed.target_id,
                    routed.kind,
                    "self_target",
                )
            )
            return EffectReceipt(routed, False, "self_target")
        target = self.get_role_runtime(routed.target_id)
        if target is None or not target.enabled:
            reason = (
                "unknown_target" if target is None else "target_disabled"
            )
            self._record_effect("effect_dropped", routed, reason=reason)
            await self.events.emit(
                EffectDropped(
                    routed.source_id,
                    routed.target_id,
                    routed.kind,
                    reason,
                )
            )
            return EffectReceipt(routed, False, reason)
        self._record_effect("effect_sent", routed)
        await self.events.emit(
            EffectDelivered(
                routed.source_id,
                routed.target_id,
                routed.kind,
                str(
                    routed.meta.get(
                        "turn_id", routed.meta.get("origin_turn_id", "")
                    )
                ),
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

    async def send_effect(self, effect: Effect) -> EffectReceipt:
        """发送一条回合内 effect：只取受理回执，不等待目标回合。"""
        return await self.deliver_effect(effect, wait=False)

    async def _submit_perceived(
        self, event: PerceivedEvent, *, inbound_checked: bool = False
    ) -> EffectReceipt:
        """按需过入站边界闸门，再构造并投递感知效果。"""
        self._append_record(
            "input_received",
            {
                "role_id": event.role_id,
                "source_id": event.source_id,
                "payload": copy.deepcopy(event.payload),
                "message_role": event.message_role,
                "activation": event.activation.value,
                "meta": copy.deepcopy(event.meta),
            },
        )
        if (
            not inbound_checked
            and self._inbound_gate is not None
            and not await self._inbound_gate(event)
        ):
            self._append_record(
                "input_rejected",
                {
                    "role_id": event.role_id,
                    "reason": "inbound_gate_rejected",
                },
            )
            await self.events.emit(
                EventDropped(
                    event.role_id,
                    "inbound_gate_rejected",
                    self._event_text(event),
                )
            )
            return EffectReceipt(
                Effect(
                    source_id=event.source_id or "",
                    target_id=event.role_id,
                    kind="perceive",
                    data=dict(event.payload),
                    message_role=event.message_role,
                    activation=event.activation,
                    meta=dict(event.meta),
                ),
                False,
                "inbound_gate_rejected",
            )
        source = event.source_id or ""
        return await self.deliver_effect(
            Effect(
                source_id=source,
                target_id=event.role_id,
                kind="perceive",
                data=dict(event.payload),
                message_role=event.message_role,
                activation=event.activation,
                meta=dict(event.meta),
            )
        )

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
        """把开放感知载荷交给节点的 perceive effect，并返回回合结果。"""
        event = PerceivedEvent(
            role_id=role_id,
            payload=dict(payload or {}),
            source_id=source_id,
            message_role=message_role,
            activation=activation,
            meta=dict(meta or {}),
        )
        receipt = await self._submit_perceived(event)
        return receipt.turn_result

    async def cancel_role(
        self, role_id: str, reason: str = "canceled"
    ) -> None:
        """立即取消目标节点的在途（提交前）与排队工作。"""
        await self.events.emit(CancelRequested(role_id, reason))
        await self.deliver_effect(
            Effect(
                source_id="",
                target_id=role_id,
                kind="cancel",
                reason=reason,
                meta={"runtime_internal": True},
            )
        )

    # -- 外部输入 --------------------------------------------------------
    @staticmethod
    def _event_text(event: object) -> str:
        """为观测事件渲染开放信号的可读文本。"""
        if isinstance(event, PerceivedEvent):
            return json.dumps(
                event.payload, ensure_ascii=False, sort_keys=True, default=str
            )
        if isinstance(event, StateUpdate):
            return json.dumps(
                event.updates, ensure_ascii=False, sort_keys=True, default=str
            )
        return str(event)

    async def submit(
        self, event: PerceivedEvent | StateUpdate
    ) -> TurnResult | None:
        """提交单个外部信号（感知或廉价状态）；保持结果顺序。"""
        results = await self.submit_batch([event])
        return results[0] if results else None

    async def submit_batch(self, events: list) -> list[TurnResult | None]:
        """提交一批外部信号；先过边界，状态先写，感知并行处理。"""
        events = list(events)
        results: list[TurnResult | None] = [None] * len(events)
        pending: list[tuple[int, PerceivedEvent]] = []
        for index, event in enumerate(events):
            if self._inbound_middleware is not None:
                event = await self._inbound_middleware(event)
                if isinstance(event, InboundDrop):
                    await self.events.emit(
                        EventDropped(
                            getattr(event.event, "role_id", ""),
                            event.reason,
                            self._event_text(event.event),
                        )
                    )
                    continue
            if self._inbound_gate is not None and not await self._inbound_gate(event):
                await self.events.emit(
                    EventDropped(
                        getattr(event, "role_id", ""),
                        "inbound_gate_rejected",
                        self._event_text(event),
                    )
                )
                continue
            handler = self._inbound_handlers.get(type(event))
            if handler is not None:
                result = handler(event)
                if inspect.isawaitable(result):
                    result = await result
                results[index] = result
                continue
            if isinstance(event, StateUpdate):
                if self._state_update_handler is not None:
                    self._state_update_handler(event.updates)
                await self.events.emit(
                    StateUpdated(tuple(str(k) for k in event.updates))
                )
                continue
            if isinstance(event, PerceivedEvent):
                pending.append((index, event))
                continue
            raise TypeError(f"未知入站信号: {event!r}")
        if pending:
            outcomes = await asyncio.gather(
                *(
                    self._submit_perceived(event, inbound_checked=True)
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

    def update_role_card(self, role_id: str, updates: dict) -> tuple[str, ...] | None:
        """通过角色域统一提交卡更新。"""
        return self.roles.update_card(role_id, updates)

    def get_role_view(self, role_id: str) -> RoleView | None:
        """返回角色只读视图。"""
        return self.roles.view(role_id)

    def get_role_history(
        self, role_id: str, limit: int | None = None
    ) -> tuple[HistoryEntry, ...] | None:
        """返回角色历史快照。"""
        return self.roles.history(role_id, limit)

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
                and self.scheduler.idle
            ):
                return

    def snapshot(self) -> dict:
        """返回 runtime 的可观测快照。"""
        return {
            "topology": self._topology.snapshot(),
            "runtimes": {
                role_runtime.id: role_runtime.snapshot()
                for role_runtime in self.list_role_runtimes()
            },
            "scheduler": self.scheduler.snapshot(),
        }
