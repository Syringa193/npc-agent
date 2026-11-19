"""对话层 runtime：唯一的输入/输出膜、逻辑时间与跨域协调者。

graph 只提供静态关系；scheduler 只提供资源许可；role 只提供持久领域。
runtime 持有角色的动态状态（RoleRuntime），并由固定相位的 StepEngine 驱动。
"""

from __future__ import annotations

import asyncio
import itertools
import logging
from typing import Callable

from npc_agent.conversation.graph.messages import (
    EffectMessage,
    PerceivedMessage,
    SpeechMessage,
)
from npc_agent.conversation.graph.topology import GraphTopology
from npc_agent.conversation.plugins.gates import GateChain
from npc_agent.conversation.plugins.host import PluginHost
from npc_agent.conversation.plugins.types import StepPhase
from npc_agent.conversation.plugins.projection import (
    ReadOnlyRoleRuntimes,
    ReadOnlyRoles,
)
from npc_agent.conversation.plugins.tool_registry import ToolRegistry
from npc_agent.conversation.role.context.builder import ContextBuilder
from npc_agent.conversation.role.effect_registry import default_effect_registry
from npc_agent.conversation.role.hooks import RoleHookAPI, RoleHooks
from npc_agent.conversation.role.manager import RoleManager
from npc_agent.conversation.role.profile import RoleProfile
from npc_agent.conversation.role.provider.base import LLMProvider
from npc_agent.conversation.role.role import Role
from npc_agent.conversation.role.services import RoleServices
from npc_agent.conversation.role.store.contracts import RoleStore
from npc_agent.conversation.runtime.initiative import RoleInitiative
from npc_agent.conversation.runtime.plugin_views import (
    ClockView,
    PluginViews,
    SchedulerView,
    TopologyView,
)
from npc_agent.conversation.runtime.control import ControlPlane
from npc_agent.conversation.runtime.epoch import EpochClock
from npc_agent.conversation.runtime.inbox import InboxPolicy, merge_all_inbox
from npc_agent.conversation.runtime.lifecycle import RoleLifecycle
from npc_agent.conversation.runtime.output_gateway import OutputGateway
from npc_agent.conversation.runtime.plan import Delivery, EpochPlan, RuntimeOutput
from npc_agent.conversation.runtime.role_runtime import RoleRuntime
from npc_agent.conversation.runtime.signals import SignalRouter
from npc_agent.conversation.runtime.step import StepEngine
from npc_agent.conversation.scheduler import Scheduler
from npc_agent.conversation.scheduler.request import TurnRequest, QueuePolicy
from npc_agent.shared.actions import default_action_registry
from npc_agent.shared.internal_effect import InternalEffect
from npc_agent.shared.events import EventStream
from npc_agent.shared.intent import TurnIntent
from npc_agent.shared.output_sink import OutputSink
from npc_agent.shared.tool_contracts import ToolGateway
from npc_agent.shared.turn import (
    CascadeOpened,
    EventDropped,
    InternalEffectRejected,
    MessageDroppedByRoute,
    MessageRouted,
    TurnResult,
    TurnToken,
    WavefrontPropagated,
    WaveStarted,
)

log = logging.getLogger(__name__)


class ConversationRuntime:
    def __init__(
        self,
        *,
        sink: OutputSink,
        events: EventStream,
        boundary,
        game_input=None,
        provider: LLMProvider,
        builder: ContextBuilder,
        store: RoleStore,
        tools: ToolRegistry,
        tool_gateway: ToolGateway | None = None,
        llm_timeout_seconds: float | None = 20.0,
        topology: GraphTopology | None = None,
        max_concurrent_llm_requests: int = 4,
        max_wavefront_steps: int = 24,
        max_turns_per_role: int = 0,
        max_initiate_per_role: int = 0,
        graph_builders: list[Callable[[Role, GraphTopology], None]] | None = None,
        role_runtime_factory: Callable[[Role, "ConversationRuntime"], RoleRuntime] | None = None,
    ) -> None:
        self.events = events
        self.boundary = boundary
        self.game_input = game_input
        self._builder = builder
        self.effects = default_effect_registry()
        self.actions = default_action_registry()
        self.roles = RoleManager(store)
        self.roles.set_services_factory(
            lambda role: RoleServices(
                context=builder,
                provider=provider,
                store=self.roles.store,
                hooks=RoleHooks(parent=self.roles.global_hooks),
                events=events,
                effects=self.effects,
                actions=self.actions,
                role_view_provider=(
                    game_input.get_role_view
                    if game_input is not None
                    else (lambda role_id: {})
                ),
                tool_gateway=tool_gateway or tools,
                llm_timeout_seconds=llm_timeout_seconds,
            )
        )
        self.topology = topology or GraphTopology()
        self.scheduler = Scheduler(
            events,
            max_steps=max_wavefront_steps,
            max_turns_per_role=max_turns_per_role,
            max_concurrent_llm_requests=max_concurrent_llm_requests,
        )
        self.clock = EpochClock()
        # barrier 档专用锁：仅 barrier 批次持有，先等在场工作 settle 再开 epoch，
        # 并彼此串行。默认（steer/direct）批次不进此锁，保持并发以便原地重载。
        self._epoch_lock = asyncio.Lock()
        self.activation_gate = GateChain()
        self.initiate_gate = GateChain()
        self.output = OutputGateway(events=events, sink=sink)
        self._runtimes: dict[str, RoleRuntime] = {}
        self._graph_builders = list(graph_builders or [])
        self._role_runtime_factory = role_runtime_factory
        self._inbox_policy: InboxPolicy = merge_all_inbox
        self._turn_sequence = itertools.count(1)

        self.lifecycle = RoleLifecycle(self)
        self.control = ControlPlane(self)
        self.initiative = RoleInitiative(
            self, max_initiate_per_role=max_initiate_per_role
        )
        self.step = StepEngine(self)
        self.plugin_views = PluginViews(
            roles=ReadOnlyRoles(self.roles),
            topology=TopologyView(self.topology),
            runtimes=ReadOnlyRoleRuntimes(self),
            scheduler=SchedulerView(self.scheduler),
            events=events,
            clock=ClockView(self.clock),
        )
        self.plugins = PluginHost(
            events=events,
            runtime=self,
            tools=tools,
            activation_gate=self.activation_gate,
            initiate_gate=self.initiate_gate,
            effects=self.effects,
            actions=self.actions,
        )
        self.signals = SignalRouter(self)

    # -- 角色运行时目录（RoleRuntimeReadPort）-----------------------------------
    def get_role_runtime(self, role_id: str) -> RoleRuntime | None:
        return self._runtimes.get(role_id)

    def all(self) -> list[RoleRuntime]:
        return list(self._runtimes.values())

    # -- 外部注册口 ------------------------------------------------------
    def register_inbound_handler(self, event_type: type, handler) -> None:
        self.signals.register_handler(event_type, handler)

    def make_role_hooks_api(self) -> RoleHookAPI:
        return RoleHookAPI(self.roles.global_hooks, builder=self._builder)

    # -- 装配 ------------------------------------------------------------
    def _create_role_runtime(self, role: Role) -> RoleRuntime:
        if self._role_runtime_factory is not None:
            return self._role_runtime_factory(role, self)
        return RoleRuntime(
            role.id,
            roles=self.roles,
            runtime=self,
            events=self.events,
            activation_gate=self.activation_gate,
            queue_policy=QueuePolicy.from_dict(role.card.queue_config),
        )

    async def open_role(self, profile: RoleProfile) -> Role:
        return await self.lifecycle.open(profile)

    def add_graph_builder(
        self, builder: Callable[[Role, GraphTopology], None]
    ) -> Callable[[], None]:
        self._graph_builders.append(builder)
        for role in self.roles.all():
            builder(role, self.topology)

        def remove() -> None:
            if builder in self._graph_builders:
                self._graph_builders.remove(builder)

        return remove

    def set_role_runtime_factory(
        self, factory: Callable | None
    ) -> Callable[[], None]:
        previous = self._role_runtime_factory
        self._role_runtime_factory = factory

        def restore() -> None:
            self._role_runtime_factory = previous

        return restore

    @property
    def inbox_policy(self) -> InboxPolicy:
        return self._inbox_policy

    def set_inbox_policy(self, policy: InboxPolicy | None) -> Callable[[], None]:
        previous = self._inbox_policy
        self._inbox_policy = policy or merge_all_inbox

        def restore() -> None:
            self._inbox_policy = previous

        return restore

    def set_scheduler_rule(self, rule: Callable | None) -> Callable[[], None]:
        return self.scheduler.set_rule(rule)

    async def apply_internal_effect(self, effect: InternalEffect) -> bool:
        return await self.control.apply_trusted_effect(effect)

    # -- 时间与令牌 ------------------------------------------------------
    def next_token(
        self, role_id: str, cascade_id: int, *, activation: int | None = None
    ) -> TurnToken:
        seq = next(self._turn_sequence)
        role_runtime = self.get_role_runtime(role_id)
        value = activation if activation is not None else (
            role_runtime.activation if role_runtime else 0
        )
        return TurnToken(
            turn_id=f"{role_id}:{seq}",
            role_id=role_id,
            turn_seq=seq,
            activation=value,
            cascade_id=cascade_id,
        )

    async def open_cascade(self) -> int:
        cascade_id = self.clock.next_epoch()
        self.scheduler.begin_cascade(cascade_id)
        await self.events.emit(CascadeOpened(cascade_id))
        return cascade_id

    # -- 调度中介 --------------------------------------------------------
    async def schedule_turn(
        self,
        role_runtime: RoleRuntime,
        intent: TurnIntent,
        priority: int,
        when_busy: str,
        cascade_id: int,
        *,
        activation: int | None = None,
        propagated: bool = False,
    ) -> TurnResult | None:
        self.step.begin(StepPhase.EXECUTION)
        token = self.next_token(role_runtime.id, cascade_id, activation=activation)
        request = TurnRequest(
            role_id=role_runtime.id,
            intent=intent,
            token=token,
            priority=priority,
            when_busy=when_busy,
            queue_policy=role_runtime.queue_policy,
            cascade_id=cascade_id,
            propagated=propagated,
        )
        return await self.scheduler.schedule(request, executor=role_runtime.run)

    # -- 入口：外部信号交给 runtime --------------------------------------
    async def submit(self, event) -> TurnResult | None:
        results = await self.signals.submit_batch([event])
        return results[0] if results else None

    async def submit_batch(self, events: list) -> list[TurnResult | None]:
        return await self.signals.submit_batch(events)

    async def deliver_inbound(
        self,
        delivery: Delivery,
        *,
        epoch: int,
        cascade_id: int,
    ) -> TurnResult | None:
        target = self.get_role_runtime(delivery.target_id)
        if target is None:
            await self.events.emit(
                EventDropped(
                    delivery.target_id, "unknown_role", delivery.event.description
                )
            )
            if delivery.reply is not None and not delivery.reply.done():
                delivery.reply.set_result(None)
            return None
        if not target.enabled:
            await self.events.emit(
                EventDropped(
                    delivery.target_id, "role_runtime_disabled", delivery.event.description
                )
            )
            if delivery.reply is not None and not delivery.reply.done():
                delivery.reply.set_result(None)
            return None
        self.step.begin(StepPhase.ADMISSION)
        reply = delivery.reply
        if reply is None:
            reply = asyncio.get_running_loop().create_future()
        message = PerceivedMessage(
            source_id="game",
            text=delivery.event.description,
            epoch=epoch,
            cascade_id=cascade_id,
            event=delivery.event,
            reply=reply,
        )
        target.receive(message)
        return await reply

    # -- 传播与输出：runtime 驱动 ----------------------------------------
    async def propagate_speech(
        self, source_id: str, text: str, token: TurnToken
    ) -> list:
        epoch = self.step.next_wave(StepPhase.PROPAGATION)
        await self.events.emit(
            WaveStarted(epoch, self.step.waves, token.cascade_id)
        )
        deliveries = []
        for edge in self.topology.out_edges(source_id):
            if edge.target_id == source_id:
                continue
            target = self.get_role_runtime(edge.target_id)
            if target is None or not target.enabled:
                continue
            message = SpeechMessage(
                source_id=source_id,
                text=text,
                seq=token.turn_seq,
                epoch=epoch,
                turn_id=token.turn_id,
                cascade_id=token.cascade_id,
            )
            routed = await self.plugins.route(edge, message)
            if routed is None:
                await self.events.emit(
                    MessageDroppedByRoute(source_id, edge.target_id, token.turn_id)
                )
                continue
            if routed is not message:
                await self.events.emit(
                    MessageRouted(source_id, edge.target_id, token.turn_id)
                )
            target.receive(routed, keep=True, activate=routed.activate)
            await self.events.emit(
                WavefrontPropagated(
                    source_id,
                    edge.target_id,
                    routed.text,
                    token.turn_id,
                    token.cascade_id,
                )
            )
            deliveries.append((edge.target_id, routed))
        return deliveries

    async def deliver_effect(
        self, source_id: str, effect: InternalEffect, token: TurnToken
    ) -> list[InternalEffect]:
        target = self.get_role_runtime(effect.target_id)
        if target is None:
            await self.events.emit(
                InternalEffectRejected(effect, "unknown_target", token.turn_id)
            )
            return []
        message = EffectMessage.from_effect(
            effect,
            source_id=source_id,
            seq=token.turn_seq,
            epoch=self.clock.current,
            turn_id=token.turn_id,
            cascade_id=token.cascade_id,
        )
        result = await self.plugins.deliver(target, message, self.topology)
        return list(result.applied)

    async def emit_output(
        self,
        role_id: str,
        response,
        token: TurnToken,
        result: TurnResult,
    ) -> list:
        self.step.begin(StepPhase.OUTPUT)
        return await self.output.dispatch(
            RuntimeOutput(
                role_id=role_id,
                response=response,
                token=token,
                result=result,
                epoch=self.clock.current,
            )
        )

    # -- 显式发起 --------------------------------------------------------
    async def initiate(self, role_id: str, goal: str):
        return await self.initiative.initiate(role_id, goal)

    # -- 收敛与观测 ------------------------------------------------------
    async def wait_idle(self) -> None:
        while True:
            runtimes = self.all()
            if runtimes:
                await asyncio.gather(
                    *(role_runtime.wait_idle() for role_runtime in runtimes),
                    return_exceptions=True,
                )
            if not any(role_runtime.busy for role_runtime in runtimes):
                return

    def snapshot(self) -> dict:
        return {
            "topology": self.topology.snapshot(),
            "runtimes": {
                role_runtime.id: role_runtime.snapshot()
                for role_runtime in self.all()
            },
            "scheduler": self.scheduler.snapshot(),
            "clock": self.clock.snapshot(),
            "step": self.step.snapshot(),
        }
