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
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from conversation.actions import ActionRegistry
from conversation.activation import (
    ActivationBindings,
    install_activation as install_default_activation,
)
from conversation.effects import (
    EffectRegistry,
    effect_turn_id,
    internal_cancel,
)
from conversation.graph import Graph
from conversation.plugins.host import PluginHost
from conversation.plugins.precommit import PrecommitChain
from conversation.role.agent.tools import ToolRegistry
from conversation.role.manager import RoleManager
from conversation.role.protocols import StoreProtocol
from conversation.role.types import (
    HistoryEntry,
    HistoryObservation,
    Record,
    RoleCard,
    RoleView,
    RoleViewOptions,
    RoleWriter,
    TrustLevel,
    StepProduct,
    TurnToken,
    to_jsonable,
)
from conversation.scheduler import (
    Scheduler,
    SchedulerOrder,
    SchedulerReadiness,
    install_causal,
    install_priority,
)
from conversation.scheduler.causal import CausalPolicy
from conversation.turn_events import (
    ActionRecoveryNeeded,
    CancelRequested,
    CompensationNeeded,
    EffectDelivered,
    EffectDropped,
    EffectRecoveryNeeded,
    InboundEventDropped,
    RoleClosed,
    RoleOpened,
    TicketCanceled,
    TurnAborted,
    TurnCompleted,
    TurnRecovered,
    TurnSettled,
)
from conversation.types import (
    Activation,
    ActivationStrategy,
    AdmissionTicket,
    Effect,
    EffectDrop,
    EffectReceipt,
    EffectResult,
    EffectTarget,
    EventStream,
    GameResponse,
    IncompleteTurn,
    InboundDrop,
    OutputSink,
    RecoveryAction,
    RecoveryPolicy,
    RecoveryReport,
    TurnAbortOutcome,
    TurnResult,
)

from .output import OutputGateway
from .recovery import (
    TURN_LEDGER_SNAPSHOT,
    LedgerState,
    RecoveryCache,
    detect_committed_steps,
    effect_payload,
    fold_action_outbox,
    fold_effect_outbox,
    fold_restart_intents,
    incomplete_turns,
    initial_states_from_snapshots,
    ledger_snapshot_data,
    load_recovery_cache,
    outbox_actions,
    outbox_effects,
    project_turn_ledger,
    record_fingerprint,
    restart_turn_from_intent,
    save_recovery_cache,
    settle_recovered_states,
)
from .role_runtime import RoleRuntime
from .turn import ResolvedStep
from .views import (
    InspectionSnapshot,
    PluginGameView,
    PluginRecords,
    PluginViews,
    RoleRuntimeViewSet,
    RoleViewSet,
    SchedulerView,
    TopologyView,
    build_inspection_snapshot,
    read_role_game_view,
)

log = logging.getLogger(__name__)


class SingleRuntime:
    """单角色对话门面，装配角色、调度、拓扑与插件并协调回合。

    只通过 RoleManager 访问角色，所有跨角色影响都走 deliver_effect；本类拥有
    结构事件与节点事件门面，MeetingRuntime 等主体会话运行时继承并替换骨架，
    不修改单角色执行机制。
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
        recovery_policy: RecoveryPolicy | None = None,
        recovery_restart_limit: int = 3,
        dedup_window: int = 10000,
        recovery_cache_path: str | Path | None = None,
        processing_timeout_seconds: float | None = None,
        usage_pricer: Callable[[str, Mapping[str, Any]], float] | None = None,
        max_queued_turns: int | None = None,
        queue_policy: str = "discard",
        queue_timeout_seconds: float | None = None,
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
            events.on_event(TicketCanceled, self._on_ticket_canceled),
        ]
        self._max_concurrent_turns = max(1, int(max_concurrent_turns))
        self._max_queued_turns = max_queued_turns
        self._queue_policy = queue_policy
        self._queue_timeout_seconds = queue_timeout_seconds
        self._scheduler = self._create_scheduler()
        self._activation = ActivationBindings()
        self._precommit_policy = PrecommitChain()
        self._output_gateway = self._create_output_gateway(output_sink)
        self._runtimes: dict[str, RoleRuntime] = {}
        # 以记录水位为起点，避免重启后复用旧 turn_id。
        self._seq = itertools.count(self._record_watermark() + 1)
        self._inbound_handlers: dict[type, Callable] = {}
        self._closed = False
        self._recovery_policy = recovery_policy
        self._recovery_restart_limit = max(0, int(recovery_restart_limit))
        self._recovered = False
        self._recovery_lock = asyncio.Lock()
        self._recovery_restarts: dict[str, IncompleteTurn] = {}
        self._recovery_pending: dict[str, IncompleteTurn] = {}
        self._delivery_ledger: dict[str, dict[str, Any]] = {}
        self._inflight_keys: set[str] = set()
        self._dedup_window = max(0, int(dedup_window))
        self._usage_totals: dict[str, dict[str, Any]] = {}
        self._usage_turns: dict[str, dict[str, Any]] = {}
        self._usage_pricer = usage_pricer
        self._recovery_cache_path = recovery_cache_path
        self._processing_timeout_seconds = (
            max(0.0, float(processing_timeout_seconds))
            if processing_timeout_seconds is not None
            else None
        )
        self._ledger_states: dict[str, Any] = {}
        self._ledger_watermark = 0
        self._action_intents: dict[str, dict[str, Any]] = {}
        self._effect_intents: dict[str, dict[str, Any]] = {}
        self._restart_intents: dict[str, dict[str, Any]] = {}
        self.recovery_report = RecoveryReport()

        self.plugin_views = PluginViews(
            roles=RoleViewSet(self.roles),
            topology=TopologyView(self._graph),
            runtimes=RoleRuntimeViewSet(self),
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
            self.events,
            max_concurrent_turns=self._max_concurrent_turns,
            max_queued=self._max_queued_turns,
            queue_policy=self._queue_policy,
            queue_timeout_seconds=self._queue_timeout_seconds,
        )

    def _create_output_gateway(self, output_sink: OutputSink) -> OutputGateway:
        """创建输出网关；扩展可替换交付/补偿策略。"""
        return OutputGateway(
            events=self.events,
            output_sink=output_sink,
            records=self.records,
        )

    # -- 回合协调（供 Turn 调用） ------------------------------------------
    def resolve_step_product(self, product: StepProduct) -> ResolvedStep:
        """在提交前解析 Runtime 命令规格，失败则不写 Role。"""
        commands = product.commands
        if commands.say is not None and not isinstance(commands.say, str):
            raise TypeError("StepCommands.say 必须是字符串或 None")
        actions = tuple(
            self._action_registry.parse(item) for item in commands.actions
        )
        effects = []
        for item in commands.effects:
            if not isinstance(item, dict) or not isinstance(item.get("kind"), str):
                raise TypeError("效果规格必须是带 kind 的对象")
            effects.append(self.effects.parse_declarable(item["kind"], item))
        return ResolvedStep(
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
        self.effects.register("perceive", self._effect_perceive)
        self.effects.register("cancel", self._effect_cancel)

    @staticmethod
    def _effect_perceive(node: EffectTarget, effect: Effect) -> EffectResult:
        """把 perceive 载荷渲染成角色视角历史，并返回是否请求开工。"""
        meta = effect.meta
        try:
            step = max(0, int(meta.get("step", 0)))
        except (TypeError, ValueError):
            step = 0
        node.record_observation(
            HistoryObservation(
                event_kind=str(meta.get("event_kind", "message")),
                content=dict(effect.data),
                modality=str(meta.get("modality", "system")),
                relation=str(meta.get("relation", "direct")),
                identified=bool(meta.get("identified", True)),
                source_id=effect.source_id or None,
                source_kind=str(meta.get("source_kind", "game")),
                trust=meta.get("trust", TrustLevel.UNTRUSTED),
                turn_id=effect_turn_id(effect),
                step=step,
                event_id=str(meta.get("event_id", "")),
                meta=dict(meta),
            )
        )
        return EffectResult(
            effect.activation is not Activation.NEVER, "recorded"
        )

    @staticmethod
    async def _effect_cancel(node: EffectTarget, effect: Effect) -> EffectResult:
        """取消节点在途（提交前）与排队工作；scope 决定是否清 pending。"""
        scope = effect.meta.get("cancel_scope", "all")
        if scope not in ("all", "turn"):
            scope = "all"
        canceled = await node.cancel(
            effect.reason or "canceled", scope=scope
        )
        return EffectResult(False, "canceled", tuple(canceled))

    # -- 生命周期：开关角色 ----------------------------------------------
    def _create_role_runtime(self, role_id: str) -> RoleRuntime:
        """按 `_role_runtime_class` 为角色创建节点动态外壳。"""
        return self._role_runtime_class(
            role_id,
            roles=self.roles,
            runtime=self,
            events=self.events,
            activation=self._activation,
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
        """打开角色，建立运行时与拓扑成员；重复打开保持原节点。

        首次打开前先做一次启动对账；若上层策略选择重开，角色登记完成后
        按已记录的触发重新发票。
        """
        if self._closed:
            raise RuntimeError("SingleRuntime 已关闭")
        await self._ensure_recovered()
        role_id = card.id
        view = self.roles.open(card, configs=configs)
        self._graph.add_member(role_id)
        runtime = self.get_role_runtime(role_id)
        if runtime is None:
            runtime = self._create_role_runtime(role_id)
            self._runtimes[role_id] = runtime
            await self.events.emit(RoleOpened(role_id))
        restart = self._recovery_restarts.pop(role_id, None)
        if restart is not None and restart.trigger is not None:
            runtime.restart_from_recovery(
                restart.trigger,
                restart.observation_seq,
                required=restart.required,
                origin_turn_id=restart.turn_id,
                meta=restart.ticket_meta,
            )
        pending_restore = self._recovery_pending.pop(role_id, None)
        if pending_restore is not None and pending_restore.trigger is not None:
            # 在重开票之后登记：activation_pending 落在 turn_ticket 之后，
            # 重开回合 settle 时按正常路径放行必跑意图。
            runtime.restore_pending(
                pending_restore.trigger,
                pending_restore.observation_seq,
                required=pending_restore.required,
                meta=pending_restore.ticket_meta,
            )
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
            self._flush_recovery_cache()

    async def _cancel_node(self, role_id: str, reason: str) -> None:
        """生命周期取消：走节点 effect 入口并等待静默；不经过路由中间件。"""
        role_runtime = self.get_role_runtime(role_id)
        if role_runtime is None:
            return
        await role_runtime.receive_effect(internal_cancel(role_id, reason))
        await role_runtime.wait_idle()

    # -- 启动对账与恢复 --------------------------------------------------
    async def _ensure_recovered(self) -> None:
        """启动对账的唯一入口；并发首次 open_role 共享同一次对账。"""
        if self._recovered:
            return
        async with self._recovery_lock:
            if self._recovered:
                return
            await self._reconcile_startup()

    async def _reconcile_startup(self) -> None:
        """用启动缓存快进并重放尾部，修复不完整 Turn 并按策略决定是否重开。"""
        cache = self._read_recovery_cache()
        if cache is not None:
            try:
                records = self.records.read(after_seq=cache.record_seq)
                states = self._fold_startup(records, cache)
            except (OSError, ValueError):
                log.warning(
                    "启动缓存不可用，回退全量重放: %s",
                    self._recovery_cache_path,
                    exc_info=True,
                )
                cache = None
        if cache is None:
            records = self.records.read()
            states = self._fold_startup(records, None)
        self._restart_intents = fold_restart_intents(
            records,
            initial=(cache.restart_intents if cache is not None else None),
        )
        turns = tuple(incomplete_turns(states))
        turns = self._upgrade_phantom_commits(turns)
        actions = tuple(outbox_actions(self._action_intents))
        effects = tuple(outbox_effects(self._effect_intents))
        reported_turns: list[IncompleteTurn] = []
        for action in actions:
            await self.events.emit(
                ActionRecoveryNeeded(
                    role_id=action.role_id,
                    turn_id=action.turn_id,
                    action_id=action.action_id,
                    action_type=action.action_type,
                )
            )
        for effect in effects:
            await self.events.emit(
                EffectRecoveryNeeded(
                    role_id=effect.target_id,
                    idempotency_key=effect.idempotency_key,
                    turn_id=effect.turn_id,
                    source_id=effect.source_id,
                    effect_kind=effect.kind,
                )
            )
        pending_candidates: dict[str, IncompleteTurn] = {}

        def stash_restart(turn: IncompleteTurn) -> None:
            """登记下一次重开意图，并把已消费次数带入新票。"""
            attempts = turn.restart_attempts + 1
            meta = dict(turn.ticket_meta)
            meta["restart_attempts"] = attempts
            self._recovery_restarts[turn.role_id] = replace(
                turn,
                restart_attempts=attempts,
                ticket_meta=meta,
            )
            self._restart_intents[turn.role_id] = {
                "role_id": turn.role_id,
                "turn_id": turn.turn_id,
                "trigger": to_jsonable(turn.trigger),
                "observation_seq": turn.observation_seq,
                "required": turn.required,
                "restart_attempts": attempts,
                "meta": to_jsonable(meta),
            }

        for turn in turns:
            meeting_id = str(turn.ticket_meta.get("meeting_id") or "")
            action = (
                RecoveryAction.REPAIR
                if meeting_id
                else self._recovery_action(turn)
            )
            restart_exhausted = (
                action is RecoveryAction.REPAIR_AND_RESTART
                and turn.status != "pending"
                and turn.restart_attempts >= self._recovery_restart_limit
            )
            if restart_exhausted:
                action = RecoveryAction.REPAIR
                turn = replace(turn, restart_exhausted=True)
                log.warning(
                    "[%s] 重开次数已达上限 %d，回合只修复不重开: %s",
                    turn.role_id,
                    self._recovery_restart_limit,
                    turn.turn_id,
                )
            reported_turns.append(turn)
            self._append_record(
                "turn_recovered",
                {
                    "role_id": turn.role_id,
                    "turn_id": turn.turn_id,
                    "action": action.value,
                    "status": turn.status,
                    "committed": turn.committed,
                    "steps_committed": turn.steps_committed,
                    "restart_attempts": turn.restart_attempts,
                    "restart_exhausted": turn.restart_exhausted,
                    "trigger": turn.trigger,
                    "observation_seq": turn.observation_seq,
                    "required": turn.required,
                    "reason": "startup_reconcile",
                },
            )
            await self.events.emit(
                TurnRecovered(
                    role_id=turn.role_id,
                    turn_id=turn.turn_id,
                    action=action.value,
                    status=turn.status,
                    committed=turn.committed,
                    steps_committed=turn.steps_committed,
                    restart_attempts=turn.restart_attempts,
                    restart_exhausted=turn.restart_exhausted,
                    reason="startup_reconcile",
                )
            )
            if meeting_id:
                await self.events.emit(
                    CompensationNeeded(
                        role_id=turn.role_id,
                        turn_id=turn.turn_id,
                        kind="meeting_interrupted",
                        reason="startup_reconcile",
                        payload={
                            "meeting_id": meeting_id,
                            "status": turn.status,
                        },
                    )
                )
            elif turn.status == "started_postcommit":
                await self.events.emit(
                    CompensationNeeded(
                        role_id=turn.role_id,
                        turn_id=turn.turn_id,
                        kind="recovered_postcommit",
                        reason="startup_reconcile",
                    )
                )
            elif (
                action is RecoveryAction.REPAIR_AND_RESTART
                and turn.trigger is not None
            ):
                if turn.status == "pending":
                    pending_candidates[turn.role_id] = turn
                else:
                    stash_restart(turn)
        for role_id, turn in pending_candidates.items():
            # 孤儿 pending 只登记为节点批次，不自动出票；角色打开后恢复，
            # 等下一条输入或宿主显式处理。有重开票的角色也先登记 pending，
            # 由重开回合 settle 后按正常路径放行。
            self._recovery_pending[role_id] = turn

        def attempts_of(intent: dict[str, Any]) -> int:
            """读取重开意图中已消费的次数；非法值按 0。"""
            value = intent.get("restart_attempts")
            if isinstance(value, bool) or not isinstance(value, int):
                return 0
            return max(0, value)

        for role_id, intent in list(self._restart_intents.items()):
            if role_id in self._recovery_restarts:
                continue
            attempts = attempts_of(intent)
            if attempts < self._recovery_restart_limit:
                continue
            turn = restart_turn_from_intent(intent)
            self._restart_intents.pop(role_id, None)
            if turn is None:
                continue
            parked = replace(turn, restart_exhausted=True)
            reported_turns.append(parked)
            log.warning(
                "[%s] 持久化重开意图已达上限 %d，不再自动重开: %s",
                role_id,
                self._recovery_restart_limit,
                turn.turn_id,
            )
            self._append_record(
                "turn_recovered",
                {
                    "role_id": role_id,
                    "turn_id": turn.turn_id,
                    "action": RecoveryAction.REPAIR.value,
                    "status": turn.status,
                    "committed": False,
                    "steps_committed": 0,
                    "restart_attempts": attempts,
                    "restart_exhausted": True,
                    "trigger": turn.trigger,
                    "observation_seq": turn.observation_seq,
                    "required": turn.required,
                    "reason": "restart_limit",
                },
            )
            await self.events.emit(
                TurnRecovered(
                    role_id=role_id,
                    turn_id=turn.turn_id,
                    action=RecoveryAction.REPAIR.value,
                    status=turn.status,
                    restart_attempts=attempts,
                    restart_exhausted=True,
                    reason="restart_limit",
                )
            )
        for role_id, intent in self._restart_intents.items():
            if role_id in self._recovery_restarts:
                continue
            turn = restart_turn_from_intent(intent)
            if turn is not None:
                self._recovery_restarts[role_id] = turn
        self.recovery_report = RecoveryReport(
            tuple(reported_turns), actions, effects
        )
        for state in states.values():
            self._append_record(
                TURN_LEDGER_SNAPSHOT, ledger_snapshot_data(state)
            )
        self._ledger_watermark = self._record_watermark()
        self._ledger_states = settle_recovered_states(
            states, watermark_seq=self._ledger_watermark
        )
        self._save_recovery_cache()
        self._recovered = True

    def _read_recovery_cache(self) -> RecoveryCache | None:
        """读取启动缓存；缺失、损坏、水位或锚点不符时返回 None。"""
        if self._recovery_cache_path is None:
            return None
        cache = load_recovery_cache(self._recovery_cache_path)
        if cache is None:
            return None
        if cache.record_seq > self._record_watermark():
            log.warning("启动缓存水位超前，回退全量重放")
            return None
        anchor = record_fingerprint(self._read_anchor(cache.record_seq))
        if anchor != cache.anchor:
            log.warning("启动缓存锚点不匹配，回退全量重放")
            return None
        return cache

    def _read_anchor(self, seq: int) -> Record | None:
        """读取水位处的一条记录，用于确认记录流没有被清空重写。"""
        if seq <= 0:
            return None
        found = self.records.read(after_seq=seq - 1, limit=1)
        if found and found[0].seq == seq:
            return found[0]
        return None

    def _fold_startup(
        self, records: list[Record], cache: RecoveryCache | None
    ) -> dict[str, LedgerState]:
        """把启动记录折叠进账本；缓存只提供越过水位的基线。"""
        if cache is not None:
            states = project_turn_ledger(records, initial=cache.states)
            self._load_delivery_ledger(
                records, seed=cache.delivery_ledger
            )
            self._load_usage_ledger(
                records,
                seed=cache.usage_totals,
                turn_seed=cache.usage_turns,
            )
            self._action_intents = fold_action_outbox(
                records, initial=cache.action_intents
            )
            self._effect_intents = fold_effect_outbox(
                records, initial=cache.effect_intents
            )
            return states
        states = self._initial_ledger_states(records)
        self._load_delivery_ledger(records)
        self._load_usage_ledger(records)
        self._action_intents = fold_action_outbox(records)
        self._effect_intents = fold_effect_outbox(records)
        return states

    @staticmethod
    def _initial_ledger_states(
        records: list[Record],
    ) -> dict[str, LedgerState]:
        """用每角色最新检查点初始化账本，再折叠其后的记录。"""
        initial, start_seq = initial_states_from_snapshots(records)
        known = set(initial)
        older_roles = {
            r.data.get("role_id")
            for r in records
            if r.seq <= start_seq
            and isinstance(r.data, dict)
            and r.data.get("role_id") not in known
        }
        folded = [
            r
            for r in records
            if r.seq > start_seq
            or (
                isinstance(r.data, dict)
                and r.data.get("role_id") in older_roles
            )
        ]
        return project_turn_ledger(folded, initial=initial)

    def _build_recovery_cache(self) -> RecoveryCache:
        """用当前账本与水位构造派生启动缓存。"""
        return RecoveryCache(
            record_seq=self._ledger_watermark,
            states=self._ledger_states,
            delivery_ledger=self._delivery_ledger,
            usage_totals=self._usage_totals,
            usage_turns=self._usage_turns,
            action_intents=self._action_intents,
            effect_intents=self._effect_intents,
            restart_intents=self._restart_intents,
            anchor=record_fingerprint(
                self._read_anchor(self._ledger_watermark)
            ),
        )

    def _save_recovery_cache(self) -> None:
        """落盘派生启动缓存；失败只记录日志。"""
        if self._recovery_cache_path is None:
            return
        try:
            save_recovery_cache(
                self._recovery_cache_path, self._build_recovery_cache()
            )
        except Exception:
            log.exception("启动缓存写入失败")

    def _flush_recovery_cache(self) -> None:
        """关闭时把缓存推进到最新记录；未对账或写入失败时跳过。"""
        if self._recovery_cache_path is None or not self._recovered:
            return
        try:
            tail = self.records.read(after_seq=self._ledger_watermark)
            self._ledger_states = project_turn_ledger(
                tail, initial=self._ledger_states
            )
            self._action_intents = fold_action_outbox(
                tail, initial=self._action_intents
            )
            self._effect_intents = fold_effect_outbox(
                tail, initial=self._effect_intents
            )
            self._restart_intents = fold_restart_intents(
                tail, initial=self._restart_intents
            )
            self._ledger_watermark = self._record_watermark()
            save_recovery_cache(
                self._recovery_cache_path, self._build_recovery_cache()
            )
        except Exception:
            log.exception("启动缓存刷新失败")

    def _upgrade_phantom_commits(
        self, turns: tuple[IncompleteTurn, ...]
    ) -> tuple[IncompleteTurn, ...]:
        """把历史已落盘但缺提交标记的悬空回合识别为已提交，只修复不重开。

        关闭 RoleStore.save 与 role_patch_committed 之间的掉电窗口：历史条目
        带 turn_id/step 戳，检测到即说明提交事实已持久化，重开会产生重复台词。
        """
        if not any(turn.status == "started_precommit" for turn in turns):
            return turns
        history_records = self.records.read(kind="msg_append")
        upgraded = []
        for turn in turns:
            if turn.status == "started_precommit" and turn.turn_id:
                detected = detect_committed_steps(
                    history_records,
                    role_id=turn.role_id,
                    turn_id=turn.turn_id,
                )
                if detected > turn.steps_committed:
                    turn = replace(
                        turn,
                        status="started_postcommit",
                        committed=True,
                        steps_committed=detected,
                    )
            upgraded.append(turn)
        return tuple(upgraded)

    def _recovery_action(self, turn: IncompleteTurn) -> RecoveryAction:
        """默认修复并重开提交前 Turn；提交后只修复，不能重放输出。"""
        if turn.status == "started_postcommit":
            return RecoveryAction.REPAIR
        if self._recovery_policy is not None:
            action = self._recovery_policy(turn)
            if isinstance(action, RecoveryAction):
                return action
        return RecoveryAction.REPAIR_AND_RESTART

    def _record_watermark(self) -> int:
        """读取当前记录流末端序号；存储实现保证连续序号。"""
        latest = getattr(self.records, "latest_seq", None)
        if isinstance(latest, int) and not isinstance(latest, bool):
            return latest
        records = self.records.read()
        return records[-1].seq if records else 0

    def resolve_action(
        self,
        role_id: str,
        turn_id: str,
        action_id: str,
        *,
        ok: bool,
        reason: str = "resolved",
    ) -> bool:
        """把启动对账发现的未落地动作标记为已处理，返回事实是否落账。"""
        record = self._append_record(
            "action_result",
            {
                "role_id": role_id,
                "turn_id": turn_id,
                "action_id": action_id,
                "action_type": "",
                "action": {},
                "ok": bool(ok),
                "reason": reason,
                "handle": None,
                "data": {},
            },
        )
        if record is None:
            return False
        self._action_intents.pop(action_id, None)
        self.recovery_report = RecoveryReport(
            self.recovery_report.turns,
            tuple(outbox_actions(self._action_intents)),
            self.recovery_report.effects,
        )
        return True

    def resolve_effect(
        self,
        idempotency_key: str,
        *,
        delivered: bool,
        reason: str = "resolved",
    ) -> bool:
        """由宿主标记未落地 effect 的处理结论，不自动重放。"""
        intent = self._effect_intents.pop(idempotency_key, None)
        if intent is None:
            return False
        record = self._append_record(
            "effect_receipt",
            {
                "role_id": str(intent.get("role_id", "")),
                "source_id": str(intent.get("source_id", "")),
                "kind": str(intent.get("kind", "")),
                "turn_id": str(intent.get("turn_id", "")),
                "trace_id": str(intent.get("trace_id", "")),
                "idempotency_key": idempotency_key,
                "accepted": bool(delivered),
                "reason": reason,
            },
        )
        if record is None:
            self._effect_intents[idempotency_key] = intent
            return False
        self._remember_delivery(
            idempotency_key,
            {
                "stage": "receipt",
                "accepted": bool(delivered),
                "reason": reason,
            },
        )
        self.recovery_report = RecoveryReport(
            self.recovery_report.turns,
            self.recovery_report.actions,
            tuple(outbox_effects(self._effect_intents)),
        )
        return True

    # -- 幂等与投递账本 --------------------------------------------------

    def _load_delivery_ledger(
        self,
        records: list[Record],
        *,
        seed: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        """从记录中恢复幂等账本，可从缓存基线继续折叠。

        input_received 是最早的受理标记：即使随后崩溃在 effect_intent 之前，
        同键输入重启后仍按 duplicate_interrupted 拒绝，不会二次受理。
        """
        ledger: dict[str, dict[str, Any]] = copy.deepcopy(seed or {})
        for record in records:
            data = record.data
            if not isinstance(data, dict):
                continue
            key = data.get("idempotency_key")
            if not isinstance(key, str) or not key:
                continue
            if record.kind == "input_received":
                ledger.setdefault(key, {"stage": "received"})
            elif record.kind == "effect_intent":
                ledger[key] = {"stage": "intent"}
            elif record.kind == "effect_receipt":
                ledger[key] = {
                    "stage": "receipt",
                    "accepted": bool(data.get("accepted")),
                    "reason": str(data.get("reason", "")),
                }
        if self._dedup_window and len(ledger) > self._dedup_window:
            for key in list(ledger)[: len(ledger) - self._dedup_window]:
                ledger.pop(key, None)
        self._delivery_ledger = ledger

    def _remember_delivery(self, key: str, value: dict[str, Any]) -> None:
        """写入去重窗口；超出上限时淘汰最旧键，记录流仍保留审计。"""
        self._delivery_ledger[key] = value
        if self._dedup_window and len(self._delivery_ledger) > self._dedup_window:
            for oldest in list(self._delivery_ledger)[
                : len(self._delivery_ledger) - self._dedup_window
            ]:
                self._delivery_ledger.pop(oldest, None)

    # -- 用量账本 --------------------------------------------------------

    def _load_usage_ledger(
        self,
        records: list[Record],
        *,
        seed: dict[str, dict[str, Any]] | None = None,
        turn_seed: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        """从 turn_usage 记录恢复角色、会话与按回合用量，可叠加缓存基线。"""
        self._usage_totals = {}
        for role_id, totals in (seed or {}).items():
            self._merge_usage(
                self._usage_totals.setdefault(role_id, {}), totals
            )
        self._usage_turns = copy.deepcopy(turn_seed or {})
        for record in records:
            data = record.data
            if record.kind != "turn_usage" or not isinstance(data, dict):
                continue
            role_id = data.get("role_id")
            if not isinstance(role_id, str) or not role_id:
                continue
            self._merge_usage(
                self._usage_totals.setdefault(role_id, {}),
                data,
            )
            turn_id = data.get("turn_id")
            if isinstance(turn_id, str) and turn_id:
                self._merge_usage(
                    self._usage_turns.setdefault(
                        turn_id,
                        {
                            "role_id": role_id,
                            "turn_id": turn_id,
                        },
                    ),
                    data,
                )
        self._trim_usage_turns()

    def record_usage(
        self,
        role_id: str,
        turn_id: str,
        usage: dict[str, Any],
        *,
        step: int | None = None,
        model: str = "",
        trace_id: str = "",
    ) -> dict[str, Any]:
        """记录一个 step 或聚合回合的规范化用量，并与输出同路径落盘。

        step 不为 None 时按步记账，steps 为 1；step 0 同时记一次 turns。这样
        中止回合中已提交的 step 仍有各自的用量事实，usage_snapshot 只做数值合计。
        cost 由装配方注入的价格函数计算；核心不内置任何模型价格。
        """
        usage = usage if isinstance(usage, dict) else {}
        normalized = {
            "role_id": role_id,
            "turn_id": turn_id,
            "step": step,
            "trace_id": trace_id or str(usage.get("trace_id", "")),
            "model": model or str(usage.get("model", "")),
            "turns": 1 if step in (None, 0) else 0,
            "steps": 0 if step is None else 1,
            "prompt_tokens": self._usage_int(
                usage.get("prompt_tokens", usage.get("input_tokens", 0))
            ),
            "completion_tokens": self._usage_int(
                usage.get("completion_tokens", usage.get("output_tokens", 0))
            ),
            "total_tokens": self._usage_int(usage.get("total_tokens", 0)),
            "cache_read_tokens": self._usage_int(
                usage.get(
                    "cache_read_input_tokens",
                    usage.get("cache_read_tokens", 0),
                )
            ),
            "cache_write_tokens": self._usage_int(
                usage.get(
                    "cache_creation_input_tokens",
                    usage.get("cache_write_tokens", 0),
                )
            ),
            "cost": self._usage_cost(
                normalized_model=model or str(usage.get("model", "")),
                usage=usage,
            ),
            "raw": dict(usage),
        }
        if normalized["total_tokens"] == 0:
            normalized["total_tokens"] = (
                normalized["prompt_tokens"]
                + normalized["completion_tokens"]
            )
        self._merge_usage(
            self._usage_totals.setdefault(role_id, {}), normalized
        )
        turn = self._usage_turns.setdefault(
            turn_id,
            {"role_id": role_id, "turn_id": turn_id, "trace_id": trace_id},
        )
        self._merge_usage(turn, normalized)
        if trace_id:
            turn["trace_id"] = trace_id
        if normalized["model"]:
            turn["model"] = normalized["model"]
        self._trim_usage_turns()
        self._append_record("turn_usage", normalized)
        return normalized

    def _usage_cost(
        self,
        *,
        normalized_model: str,
        usage: dict[str, Any],
    ) -> float:
        """优先采用 provider 自带成本，否则调用宿主价格函数。"""
        raw_cost = usage.get("cost")
        if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool):
            return max(0.0, float(raw_cost))
        if self._usage_pricer is None:
            return 0.0
        try:
            cost = self._usage_pricer(normalized_model, usage)
        except Exception:
            log.warning("usage 价格函数失败", exc_info=True)
            return 0.0
        if isinstance(cost, bool) or not isinstance(cost, (int, float)):
            return 0.0
        return max(0.0, float(cost))

    def _trim_usage_turns(self) -> None:
        """只保留最近的按回合聚合，完整数据仍可从记录流重建。"""
        limit = 500
        if len(self._usage_turns) <= limit:
            return
        for turn_id in list(self._usage_turns)[: len(self._usage_turns) - limit]:
            self._usage_turns.pop(turn_id, None)

    @staticmethod
    def _usage_int(value: Any) -> int:
        """把 provider 报告的用量字段安全归一为非负整数。"""
        if isinstance(value, bool):
            return int(value)
        try:
            return max(0, int(value or 0))
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _merge_usage(total: dict[str, Any], data: dict[str, Any]) -> None:
        """把一条用量记录按数值字段累加进合计。"""
        for key, value in data.items():
            if key in {
                "role_id",
                "turn_id",
                "step",
                "raw",
                "model",
                "trace_id",
            }:
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            total[key] = total.get(key, 0) + value
        total["total_tokens"] = total.get(
            "total_tokens",
            total.get("prompt_tokens", 0) + total.get("completion_tokens", 0),
        )

    def usage_snapshot(self) -> dict[str, Any]:
        """返回按回合、角色与会话的用量合计和派生缓存命中率。"""
        session: dict[str, Any] = {}
        for totals in self._usage_totals.values():
            self._merge_usage(session, totals)
        roles = copy.deepcopy(self._usage_totals)
        turns = copy.deepcopy(self._usage_turns)
        for bucket in [session, *roles.values(), *turns.values()]:
            self._decorate_usage(bucket)
        return {"roles": roles, "turns": turns, "session": session}

    @staticmethod
    def _decorate_usage(bucket: dict[str, Any]) -> None:
        """补上缓存命中率；token/cost 合计仍保持可累加的原始字段。"""
        prompt = int(bucket.get("prompt_tokens", 0) or 0)
        cache_read = int(bucket.get("cache_read_tokens", 0) or 0)
        bucket["cache_hit_ratio"] = (
            round(cache_read / prompt, 4) if prompt > 0 else 0.0
        )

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

    def apply_turn_audience(self, ticket: AdmissionTicket) -> None:
        """在叫号后的 Turn 执行前绑定该票的定向受众。

        受众来自 AdmissionTicket.meta 的 audience/audience_visible；投递阶段
        已校验路由能力，这里只做兜底转换，避免恢复出的旧票据因缺少能力崩溃。
        """
        raw = ticket.meta.get("audience")
        if raw is None:
            return
        targets = self._normalize_audience(raw)
        if targets is None or not self._graph.audience_enabled:
            log.warning(
                "[%s] 无法应用定向受众: %r", ticket.role_id, raw
            )
            return
        self._graph.direct(
            ticket.ticket_id,
            targets,
            visible=ticket.meta.get("audience_visible") is True,
        )

    def clear_turn_audience(self, turn_id: str) -> None:
        """清理未走正常传播收尾的定向受众标记。"""
        self._graph.finish_turn(turn_id)

    def _on_turn_completed(self, event: TurnCompleted) -> None:
        """把已提交回合交给 Graph 做逐边传播。"""
        self._graph.transmit_turn(event)

    def _on_turn_aborted(self, event: TurnAborted) -> None:
        """中止回合不再保留定向受众。"""
        self._graph.finish_turn(event.turn_id)

    def _on_turn_settled(self, event: TurnSettled) -> None:
        """无待传播任务时清理该回合的定向受众。"""
        self._graph.finish_turn(event.turn_id)

    def _on_ticket_canceled(self, event: TicketCanceled) -> None:
        """未叫号的票被撤销时释放可能的定向受众标记。"""
        self._graph.finish_turn(event.ticket_id)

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

    def direct_speech(
        self, turn_id: str, targets: Any, *, visible: bool = False
    ) -> None:
        """标记一个回合的定向受众与身份可见性。"""
        self._graph.direct(turn_id, targets, visible=visible)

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

    @staticmethod
    def _normalize_audience(raw: Any) -> tuple[str, ...] | None:
        """把开放受众声明收敛为去重角色 id 元组；非法类型返回 None。

        字符串按单个角色处理，可迭代对象按顺序去重；空字符串与空元素被跳过，
        空集合是合法的静默受众。该键在 meta 中稳定存在，属于工作元数据而不
        进入角色历史语义。
        """
        if isinstance(raw, str):
            return (raw,) if raw else None
        if isinstance(raw, Mapping):
            raw = list(raw)
        try:
            items = list(raw)
        except TypeError:
            return None
        targets: list[str] = []
        for item in items:
            text = str(item).strip() if item is not None else ""
            if text:
                targets.append(text)
        return tuple(dict.fromkeys(targets))

    def _ensure_trace(self, effect: Effect) -> Effect:
        """为缺少 trace_id 的入站效果补齐稳定关联键。

        宿主可在 effect.meta 显式传入 trace_id；幂等键是天然的请求关联键，
        没有时生成一次性 trace。补齐只发生在内存副本上，不改变调用方对象。
        """
        if str(effect.meta.get("trace_id", "")):
            return effect
        trace_id = effect.idempotency_key or f"trace:{uuid.uuid4().hex[:16]}"
        return replace(
            effect,
            meta={**effect.meta, "trace_id": trace_id},
        )

    def _append_record(self, kind: str, data: dict[str, Any]) -> Record | None:
        """尽力记录执行事实，记录失败不改变对话机制，成功时返回实际记录。"""
        try:
            return self.records.append(kind, to_jsonable(data))
        except Exception:
            log.exception(
                "[%s] 执行记录失败: %s", data.get("role_id", "session"), kind
            )
            return None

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
                "trace_id": str(effect.meta.get("trace_id", "")),
                "effect": {
                    "data": effect.data,
                    "message_role": effect.message_role,
                    "activation": effect.activation.value,
                    "reason": effect.reason,
                    "meta": effect.meta,
                },
                **extra,
            },
        )

    async def deliver_effect(
        self, effect: Effect, *, wait: bool = True, _reserved: bool = False
    ) -> EffectReceipt:
        """唯一投递路径，支持路由钩子、自目标拒绝与可选结果等待。

        路由前后都拒绝 source==target；accepted 只表示 handler 受理，不保证激活
        或完成。Turn 内用 wait=False 只取回执，外部 perceive 才等待结果。幂等键
        在路由前预留，并发重复投递不会绕过账本产生第二次观察。
        """
        effect = self._ensure_trace(effect)
        if self._closed:
            return await self._drop_effect(effect, "runtime_closed")
        if effect.source_id and effect.source_id == effect.target_id:
            return await self._drop_effect(effect, "self_target")
        key = effect.idempotency_key
        owns_key = bool(key) and not _reserved
        if owns_key:
            rejected = self._reserve_key(key)
            if rejected is not None:
                return rejected
        try:
            return await self._deliver_effect(effect, wait=wait)
        finally:
            if owns_key:
                self._inflight_keys.discard(key)

    async def _deliver_effect(
        self, effect: Effect, *, wait: bool
    ) -> EffectReceipt:
        """在幂等键已预留后执行路由、意图记录与目标投递。"""
        key = effect.idempotency_key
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
        if routed.meta.get("audience") is not None:
            targets = self._normalize_audience(routed.meta.get("audience"))
            if targets is None:
                return await self._drop_effect(routed, "audience_invalid")
            if not self._graph.audience_enabled:
                return await self._drop_effect(routed, "audience_unsupported")
            routed = replace(
                routed, meta={**routed.meta, "audience": targets}
            )
        if key:
            self._remember_delivery(key, {"stage": "intent"})
            intent_data = {
                "role_id": routed.target_id,
                "source_id": routed.source_id,
                "kind": routed.kind,
                "turn_id": effect_turn_id(routed),
                "trace_id": str(routed.meta.get("trace_id", "")),
                "idempotency_key": key,
                "effect": effect_payload(routed),
            }
            self._effect_intents[key] = intent_data
            self._append_record("effect_intent", intent_data)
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
        if key:
            self._remember_delivery(
                key,
                {
                    "stage": "receipt",
                    "accepted": receipt.accepted,
                    "reason": receipt.reason,
                },
            )
            receipt_record = self._append_record(
                "effect_receipt",
                {
                    "role_id": routed.target_id,
                    "source_id": routed.source_id,
                    "kind": routed.kind,
                    "turn_id": effect_turn_id(routed),
                    "trace_id": str(routed.meta.get("trace_id", "")),
                    "idempotency_key": key,
                    "accepted": receipt.accepted,
                    "reason": receipt.reason,
                },
            )
            if receipt_record is not None:
                self._effect_intents.pop(key, None)
        return receipt

    def _reserve_key(self, key: str) -> EffectReceipt | None:
        """为幂等键占位；重复请求返回拒绝回执，成功返回 None。"""
        duplicate = self._duplicate_receipt(key)
        if duplicate is not None:
            return duplicate
        if key in self._inflight_keys:
            return EffectReceipt(False, "duplicate_inflight")
        self._inflight_keys.add(key)
        return None

    def _duplicate_receipt(self, key: str) -> EffectReceipt | None:
        """命中幂等账本时返回原受理摘要；意图未落地按未确认处理。"""
        seen = self._delivery_ledger.get(key)
        if seen is None:
            return None
        if seen.get("stage") == "receipt":
            return EffectReceipt(
                bool(seen.get("accepted")),
                "duplicate",
                None,
            )
        return EffectReceipt(False, "duplicate_interrupted", None)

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
        self,
        effect: Effect,
        *,
        inbound_checked: bool = False,
        claimed: bool = False,
        wait: bool = True,
    ) -> EffectReceipt:
        """记录外部效果，按需过入站边界闸门，再投递到目标节点。

        幂等键在写输入与过闸门之前检查；同一键在投递期间只允许一个请求，
        重复请求不再产生第二条 input_received。claimed 表示调用方已经预留键，
        由调用方负责释放。wait=False 只取受理回执，不等待目标回合结果。
        """
        effect = self._ensure_trace(effect)
        key = effect.idempotency_key
        owns_key = bool(key) and not claimed
        if owns_key:
            rejected = self._reserve_key(key)
            if rejected is not None:
                return rejected
        try:
            self._append_record(
                "input_received",
                {
                    "target_id": effect.target_id,
                    "source_id": effect.source_id,
                    "kind": effect.kind,
                    "data": effect.data,
                    "message_role": effect.message_role,
                    "activation": effect.activation.value,
                    "preempt": effect.preempt,
                    "idempotency_key": effect.idempotency_key,
                    "trace_id": str(effect.meta.get("trace_id", "")),
                    "meta": effect.meta,
                },
            )
            if key:
                self._remember_delivery(key, {"stage": "received"})
            if (
                not inbound_checked
                and self._inbound_gate is not None
                and not await self._inbound_gate(effect)
            ):
                await self._drop_inbound(effect, "inbound_gate_rejected")
                return EffectReceipt(False, "inbound_gate_rejected")
            return await self.deliver_effect(
                effect, wait=wait, _reserved=bool(key)
            )
        finally:
            if owns_key:
                self._inflight_keys.discard(key)

    async def submit_effect(
        self, effect: Effect, *, wait: bool = True
    ) -> EffectReceipt:
        """外部作用域提交单条 effect，返回完整受理回执。

        与 perceive_role 共用记录、闸门与投递路径，只是保留 accepted/reason/
        turn_result；wait=False 只等待受理，不等待目标回合。节点内部发送仍走
        send_effect/deliver_effect。
        """
        if not isinstance(effect, Effect):
            raise TypeError("submit_effect 需要 Effect")
        return await self._submit_effect(effect, wait=wait)

    async def perceive_role(
        self,
        role_id: str,
        payload: dict | None = None,
        *,
        source_id: str | None = None,
        message_role: str = "system",
        activation: Activation = Activation.AUTO,
        preempt: bool = False,
        meta: dict | None = None,
        idempotency_key: str = "",
    ) -> TurnResult | None:
        """把开放感知载荷构造为 perceive effect 并交给目标节点。"""
        effect = Effect(
            source_id=source_id or "",
            target_id=role_id,
            kind="perceive",
            data=dict(payload or {}),
            message_role=message_role,
            activation=activation,
            preempt=preempt,
            meta=dict(meta or {}),
            idempotency_key=idempotency_key,
        )
        receipt = await self._submit_effect(effect)
        return receipt.turn_result

    async def abort_turn(
        self,
        role_id: str,
        reason: str = "aborted",
        *,
        timeout: float | None = None,
    ) -> TurnAbortOutcome:
        """主动关闭目标节点的排队票与活跃 Turn；不主动丢弃 pending。"""
        runtime = self.get_role_runtime(role_id)
        if runtime is None:
            return TurnAbortOutcome.NO_TURN
        return await runtime.abort_turn(reason, timeout=timeout)

    async def cancel_role(
        self, role_id: str, reason: str = "canceled"
    ) -> None:
        """立即取消目标节点的在途（提交前）与排队工作。"""
        await self.events.emit(CancelRequested(role_id, reason))
        await self.deliver_effect(internal_cancel(role_id, reason))

    def update_role_card(self, role_id: str, updates: dict) -> tuple[str, ...] | None:
        """通过目标节点的卡更新入口提交管理性更新。

        卡/配置与观察一样实时生效，活跃 Turn 的下一次请求会读到新版本；关闭中的
        节点拒绝更新。不能直接调用 RoleManager.apply，否则会绕过节点同步与版本记录。
        """
        node = self.get_role_runtime(role_id)
        if node is None:
            return None
        return node.update_card(updates, writer=RoleWriter.HOST)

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
        trace_id = (
            str(event.meta.get("trace_id", ""))
            if isinstance(event, Effect)
            else ""
        )
        self._append_record(
            "input_dropped",
            {
                "target_id": target_id,
                "reason": reason,
                "trace_id": trace_id,
                "text": text,
            },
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
        pending: list[tuple[int, Effect, bool]] = []
        claimed_keys: set[str] = set()
        try:
            for index, event in enumerate(events):
                claimed = False
                if isinstance(event, Effect):
                    event = self._ensure_trace(event)
                if isinstance(event, Effect) and event.idempotency_key:
                    key = event.idempotency_key
                    duplicate = self._duplicate_receipt(key)
                    if duplicate is not None:
                        results[index] = duplicate.turn_result
                        continue
                    if key in self._inflight_keys:
                        continue
                    self._inflight_keys.add(key)
                    claimed_keys.add(key)
                    claimed = True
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
                    pending.append((index, event, claimed))
                    continue
                raise TypeError(f"未知入站信号: {event!r}")
            if pending:
                outcomes = await asyncio.gather(
                    *(
                        self._submit_effect(
                            event, inbound_checked=True, claimed=claimed
                        )
                        for _, event, claimed in pending
                    )
                )
                for (index, _, _), outcome in zip(pending, outcomes):
                    results[index] = outcome.turn_result
            return results
        finally:
            for key in claimed_keys:
                self._inflight_keys.discard(key)

    # -- 只读查询 --------------------------------------------------------
    @property
    def processing_timeout_seconds(self) -> float | None:
        """回合内系统处理预算（不含模型等待）；None 表示不额外限制。"""
        return self._processing_timeout_seconds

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

    def game_view_revision(self, role_id: str) -> int:
        """读取游戏视图版本；未提供 GameInputPort 或版本时返回 0。"""
        view = read_role_game_view(self._game_input, role_id)
        return view.revision if view is not None else 0

    def trace_records(self, trace_id: str) -> list[Record]:
        """返回同一 trace 的输入、回合、动作、效果与用量记录。"""
        if not trace_id:
            return []
        selected: list[Record] = []
        for record in self.records.read():
            data = record.data
            if not isinstance(data, dict):
                continue
            if data.get("trace_id") == trace_id:
                selected.append(record)
                continue
            meta = data.get("meta")
            if isinstance(meta, dict) and meta.get("trace_id") == trace_id:
                selected.append(record)
                continue
            effect = data.get("effect")
            if isinstance(effect, dict):
                effect_meta = effect.get("meta")
                if (
                    isinstance(effect_meta, dict)
                    and effect_meta.get("trace_id") == trace_id
                ):
                    selected.append(record)
                    continue
        return selected

    # -- 令牌与序号 ------------------------------------------------------
    def _next_seq(self) -> int:
        """全局生成序号；只做观测戳与稳定排序，无因果语义。"""
        return next(self._seq)

    def new_turn_token(
        self, role_id: str, generation: int, trace_id: str = ""
    ) -> TurnToken:
        """创建下一个回合令牌；trace_id 从触发输入继承。"""
        seq = self._next_seq()
        return TurnToken(
            turn_id=f"{role_id}:{seq}",
            role_id=role_id,
            turn_seq=seq,
            generation=generation,
            trace_id=trace_id,
        )

    # -- 收敛与观测 ------------------------------------------------------
    async def wait_idle(self) -> None:
        """等待活跃 Turn、可派发票与在途 settle。

        被 READY 规则持留的票与不会自己运行的孤儿 pending 不阻塞收敛；
        所有角色都以账本谓词 + 事件等待，不再用全局快照轮询。
        """
        while True:
            await self.plugins.wait_idle()
            runtimes = self.list_role_runtimes()
            waits = [
                asyncio.create_task(role_runtime.wait_idle())
                for role_runtime in runtimes
                if not role_runtime.idle
            ]
            if waits:
                try:
                    await asyncio.wait(
                        waits, return_when=asyncio.FIRST_COMPLETED
                    )
                finally:
                    for task in waits:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*waits, return_exceptions=True)
                continue
            if self._scheduler.idle:
                return
            # 调度器仍忙但角色都暂时显示空闲：给派发/叫号一拍，
            # 避免发票与入队之间的窗口被误判为收敛。
            await asyncio.sleep(0.01)

    def inspect(self) -> InspectionSnapshot:
        """返回稳定的只读观察快照，供宿主面板与调试面读取。"""
        return build_inspection_snapshot(self)

    def snapshot(self) -> dict:
        """返回 runtime 的可观测快照。"""
        return {
            "graph": self._graph.snapshot(),
            "runtimes": {
                role_runtime.id: role_runtime.snapshot()
                for role_runtime in self.list_role_runtimes()
            },
            "scheduler": self._scheduler.snapshot(),
            "recovery": {
                "cache": self._recovery_cache_path is not None,
                "watermark_seq": self._ledger_watermark,
                "incomplete_turns": len(self.recovery_report.turns),
                "open_actions": len(self.recovery_report.actions),
                "open_effects": len(self.recovery_report.effects),
            },
            "usage": self.usage_snapshot(),
        }
