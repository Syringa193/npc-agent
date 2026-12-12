"""系统组合根：组合 inbound、outbound 与对话层，不干涉对话层内部。

外部只通过门面方法给 runtime 传话（perceive_role/submit/deliver_effect 等）并
接收结果。角色依赖、共享注册表与工厂都在这里装配：runtime 只接收现成的
RoleManager 与注册表，Role 自己持有依赖并直接执行回合。

组合根只公开 events/records/runtime/roles 四个装配期访问点（订阅、审计、扩展
方法与离线重建）；分发器、边界钩子与各注册表是内部件，外部经门面方法使用。
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from conversation.actions import ActionRegistry
from conversation.effects import EffectRegistry
from conversation.plugins.api import PluginAPI
from conversation.response_parse import DefaultResponseParser, DefaultResultRouter
from conversation.role.agent.tools import ToolRegistry
from conversation.role.history import HistoryRenderers
from conversation.role.hooks import RoleHookAPI
from conversation.role.manager import RoleManager
from conversation.role.protocols import (
    ContextContributor,
    ContextProtocol,
    ProviderProtocol,
    ResponseParser,
    ResultRouter,
    StoreProtocol,
    ToolGateway,
)
from conversation.role.role import Role
from conversation.role.store.role_store import RoleStore
from conversation.role.types import (
    HistoryEntry,
    HistoryObservation,
    Record,
    RoleCard,
    RoleView,
    RoleWritePolicy,
)
from conversation.runtime import SingleRuntime
from conversation.types import (
    Activation,
    ActivationStrategy,
    Effect,
    EffectReceipt,
    EventStream,
    EventStreamView,
    InspectionSnapshot,
    RecoveryPolicy,
    RecoveryReport,
    TurnAbortOutcome,
    TurnResult,
)
from inbound.input_port import GameInputPort
from interfaces import BoundaryHooks, InterfaceAPI
from outbound.dispatcher import ActionDispatcher
from outbound.output_port import GameOutputPort


class _RuntimeFacade:
    """Pipeline 与 GameSession 共用的 runtime 薄转发层。

    这里只放对 SingleRuntime / RoleManager 的无状态转发，避免两个宿主门面各自
    维护一份逐字重复的方法；组合根字段（events/records/provider 等）不在此层。
    """

    _runtime: SingleRuntime
    _roles: RoleManager

    @property
    def recovery_report(self) -> RecoveryReport:
        """返回本次启动对账报告；未启动过对账时为空。"""
        return self._runtime.recovery_report

    async def abort_turn(
        self,
        role_id: str,
        reason: str = "aborted",
        *,
        timeout: float | None = None,
    ) -> TurnAbortOutcome:
        """主动关闭目标节点的排队票与活跃 Turn；不主动丢弃 pending。"""
        return await self._runtime.abort_turn(
            role_id, reason, timeout=timeout
        )

    def resolve_action(
        self,
        role_id: str,
        turn_id: str,
        action_id: str,
        *,
        ok: bool,
        reason: str = "resolved",
    ) -> bool:
        """标记启动对账发现的未落地动作已处理，返回事实是否落账。"""
        return self._runtime.resolve_action(
            role_id, turn_id, action_id, ok=ok, reason=reason
        )

    def resolve_effect(
        self,
        idempotency_key: str,
        *,
        delivered: bool,
        reason: str = "resolved",
    ) -> bool:
        """标记启动对账发现的未落地 effect 已处理，不自动重放。"""
        return self._runtime.resolve_effect(
            idempotency_key, delivered=delivered, reason=reason
        )

    def usage_snapshot(self) -> dict:
        """返回按回合、角色与会话的 token/缓存/成本合计。"""
        return self._runtime.usage_snapshot()

    def trace_records(self, trace_id: str) -> list[Record]:
        """返回同一 trace 关联的记录事实。"""
        return self._runtime.trace_records(trace_id)

    # -- 插件装配 --------------------------------------------------------
    def make_api(self) -> PluginAPI:
        """创建表层插件注册 API。"""
        return self._runtime.plugins.api()

    def make_role_hooks_api(self) -> RoleHookAPI:
        """创建绑定共享角色钩子的注册 API。"""
        return RoleHookAPI(self._roles.hooks)

    def register_inbound_handler(
        self, event_type: type, handler: Callable
    ) -> Callable[[], None]:
        """注册自定义入站信号处理器，返回撤销函数。"""
        return self._runtime.register_inbound_handler(event_type, handler)

    # -- 外部传话（event = 门面方法）-------------------------------------
    async def submit(self, event: object) -> TurnResult | None:
        """提交一个外部信号；节点操作必须是 Effect，扩展事件走注册处理器。"""
        return await self._runtime.submit(event)

    async def submit_effect(
        self, effect: Effect, *, wait: bool = True
    ) -> EffectReceipt:
        """提交单条 effect，返回完整受理回执与可选回合结果。"""
        return await self._runtime.submit_effect(effect, wait=wait)

    async def submit_batch(self, events: list[object]) -> list[TurnResult | None]:
        """按输入顺序提交外部信号，但不串行化角色执行。

        批次只保证门面调用顺序，不创建批次屏障；Effect 走节点投递，扩展事件
        由注册的 inbound handler 处理，角色之间默认并行。
        """
        return await self._runtime.submit_batch(events)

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
        """把开放感知载荷交给角色。"""
        return await self._runtime.perceive_role(
            role_id,
            payload,
            source_id=source_id,
            message_role=message_role,
            activation=activation,
            preempt=preempt,
            meta=meta,
            idempotency_key=idempotency_key,
        )

    def set_default_activation_strategy(
        self, strategy: ActivationStrategy | None
    ) -> ActivationStrategy | None:
        """设置未覆盖角色使用的默认激活策略，返回旧策略。"""
        return self._runtime.set_default_activation_strategy(strategy)

    def set_role_activation_strategy(
        self, role_id: str, strategy: ActivationStrategy | None
    ) -> ActivationStrategy | None:
        """为单个角色绑定激活策略；None 清除覆盖并回退默认。"""
        return self._runtime.set_role_activation_strategy(role_id, strategy)

    async def open_role(
        self,
        card: RoleCard,
        *,
        configs: dict | None = None,
    ) -> RoleView:
        """打开角色并返回只读视图快照；configs 是可选开放配置袋。"""
        return await self._runtime.open_role(card, configs=configs)

    async def close_role(
        self,
        role_id: str,
        reason: str = "",
        *,
        drain: bool = True,
        drain_timeout: float | None = 30.0,
    ) -> None:
        """关闭角色；默认先 drain 活跃 Turn，再归档。"""
        await self._runtime.close_role(
            role_id,
            reason,
            drain=drain,
            drain_timeout=drain_timeout,
        )

    async def update_edge(
        self,
        source_id: str,
        target_id: str,
        config: dict | None = None,
        reason: str = "",
    ) -> None:
        """增删拓扑边；config=None 表示删除。"""
        await self._runtime.update_edge(source_id, target_id, config, reason)

    def enable_channel_permissions(
        self, permissions: dict[tuple[str, str], dict] | None = None
    ) -> None:
        """在已安装的通道路由上启用或替换整张权限表。"""
        self._runtime.enable_channel_permissions(permissions)

    def direct_speech(
        self,
        turn_id: str,
        targets: Iterable[str],
        *,
        visible: bool = False,
    ) -> None:
        """标记一个回合的定向受众与身份可见性。"""
        self._runtime.direct_speech(turn_id, targets, visible=visible)

    def clear_direct_speech(self, turn_id: str) -> None:
        """清除一个回合的定向受众。"""
        self._runtime.clear_direct_speech(turn_id)

    def set_channel_permission(
        self, source_id: str, target_id: str, data: dict | None
    ) -> None:
        """设置一条通道权限。"""
        self._runtime.set_channel_permission(source_id, target_id, data)

    def remove_channel_permission(
        self, source_id: str, target_id: str
    ) -> None:
        """删除一条通道权限。"""
        self._runtime.remove_channel_permission(source_id, target_id)

    async def cancel_role(
        self, role_id: str, reason: str = "canceled"
    ) -> None:
        """取消角色在途（提交前）与排队工作。"""
        await self._runtime.cancel_role(role_id, reason)

    async def deliver_effect(self, effect: Effect) -> EffectReceipt:
        """通过唯一 effect 入口投递可信命令，并返回受理回执。

        accepted 只表示目标 handler 受理，不保证激活或完成回合；自目标在投递
        入口拒绝，Turn 内发送使用 runtime 的 wait=False 路径避免跨回合同步阻塞。
        """
        return await self._runtime.deliver_effect(effect)

    def update_role_card(self, role_id: str, updates: dict) -> tuple[str, ...] | None:
        """通过目标节点的卡更新入口提交管理性更新。"""
        return self._runtime.update_role_card(role_id, updates)

    # -- 只读查询 --------------------------------------------------------
    def get_role_view(self, role_id: str) -> RoleView | None:
        """返回角色只读视图。"""
        return self._runtime.get_role_view(role_id)

    def get_role_history(
        self, role_id: str, limit: int | None = None
    ) -> tuple[HistoryEntry, ...] | None:
        """返回角色历史快照。"""
        return self._runtime.get_role_history(role_id, limit)

    def list_role_ids(self) -> tuple[str, ...]:
        """返回已打开角色 id。"""
        return self._runtime.list_role_ids()

    def get_role_records(self, role_id: str) -> list[Record]:
        """返回一个角色的权威记录流。"""
        return self._runtime.get_role_records(role_id)

    def routing_snapshot(self) -> dict:
        """返回通道路由的只读快照。"""
        return self._runtime.routing_snapshot()

    def inspect(self) -> InspectionSnapshot:
        """返回稳定的只读观察快照（角色活动、拓扑、调度、用量与恢复）。"""
        return self._runtime.inspect()

    def snapshot(self) -> dict:
        """返回 runtime 与插件能力的观测快照。"""
        return {
            **self._runtime.snapshot(),
            "plugins": self._runtime.plugins.capabilities(),
        }

    async def wait_idle(self) -> None:
        """等待对话层全部工作结束。"""
        await self._runtime.wait_idle()


class Pipeline(_RuntimeFacade):
    """系统组合根：装配共享注册表、角色服务与 runtime，只做薄转发。

    Pipeline 不解释剧情或世界语义，也不返回活 Role；外部统一通过门面方法传话，
    具体准入、提交和交付仍由 SingleRuntime 负责。游戏默认入口是 GameSession；
    本类保留给高级嵌入、恢复工具与测试，公开 runtime/roles 两个装配期访问点。
    """

    def __init__(
        self,
        llm_provider: ProviderProtocol,
        context_builder: ContextProtocol,
        record_store: StoreProtocol,
        game_input: GameInputPort | None,
        game_output: GameOutputPort,
        *,
        tool_registry: ToolRegistry | None = None,
        max_concurrent_turns: int = 4,
        llm_timeout_seconds: float | None = 20.0,
        stream_say: bool = False,
        tool_gateway: ToolGateway | None = None,
        runtime_cls: type[SingleRuntime] = SingleRuntime,
        runtime_kwargs: dict[str, Any] | None = None,
        response_parser: ResponseParser | None = None,
        result_router: ResultRouter | None = None,
        role_write_policy: RoleWritePolicy | None = None,
        recovery_policy: RecoveryPolicy | None = None,
        recovery_cache_path: str | Path | None = None,
        processing_timeout_seconds: float | None = None,
        usage_pricer=None,
        max_queued_turns: int | None = None,
        queue_policy: str = "discard",
        queue_timeout_seconds: float | None = None,
        async_checkpoints: bool = False,
    ) -> None:
        """创建共享注册表、角色管理器、边界钩子与对话层 runtime。

        action/effect/tool/role-update 注册表由全角色共享；RoleManager 通过
        role_factory 构造直接持有依赖的 Role。response_parser/result_router 由
        装配期注入；自定义 tool gateway 必须同时提供执行与 schema。stream_say
        只开启提交前的台词增量投影，是否真正流出仍由 provider/输出端口能力决定。
        runtime_kwargs 只承载 runtime_cls 的额外构造参数，不能覆盖本组合根的固定接缝。
        """
        self.events = EventStream()
        self.records = record_store
        self._boundary = BoundaryHooks()
        self._dispatcher = ActionDispatcher(
            game_output=game_output,
            boundary=self._boundary,
            events=self.events,
            records=record_store,
        )
        self._tools = tool_registry if tool_registry is not None else ToolRegistry()
        self._effects = EffectRegistry()
        self._actions = ActionRegistry()
        self._context_builder = context_builder
        self._llm_provider = llm_provider
        self._provider_closed = False
        gateway = tool_gateway if tool_gateway is not None else self._tools
        turn_parser = response_parser or DefaultResponseParser()
        turn_router = result_router or DefaultResultRouter()
        checkpoint_dir = (
            Path(recovery_cache_path).parent / "role-checkpoints"
            if recovery_cache_path is not None
            else None
        )
        role_store = RoleStore(
            record_store,
            checkpoint_dir=checkpoint_dir,
            async_checkpoints=async_checkpoints,
        )
        self._role_store = role_store
        self._history_renderers = HistoryRenderers()
        self._roles = RoleManager(
            role_store,
            role_factory=lambda state, hooks: Role(
                state.card,
                state.history,
                configs=state.configs,
                last_seq=state.last_seq,
                context=context_builder,
                provider=llm_provider,
                records=record_store,
                role_store=role_store,
                hooks=hooks,
                events=self.events,
                tool_gateway=gateway,
                history_renderer=self._history_renderers,
                llm_timeout_seconds=llm_timeout_seconds,
                write_policy=role_write_policy,
                response_parser=turn_parser,
                result_router=turn_router,
            ),
        )

        try:
            self._runtime = runtime_cls(
                output_sink=self._dispatcher,
                events=self.events,
                records=record_store,
                roles=self._roles,
                effects=self._effects,
                action_registry=self._actions,
                tool_registry=self._tools,
                game_input=game_input,
                max_concurrent_turns=max_concurrent_turns,
                stream_say=stream_say,
                inbound_gate=self._boundary.event_received,
                inbound_middleware=self._boundary.inbound,
                recovery_policy=recovery_policy,
                recovery_cache_path=recovery_cache_path,
                processing_timeout_seconds=processing_timeout_seconds,
                usage_pricer=usage_pricer,
                max_queued_turns=max_queued_turns,
                queue_policy=queue_policy,
                queue_timeout_seconds=queue_timeout_seconds,
                **(runtime_kwargs or {}),
            )
        except Exception:
            role_store.close_checkpoints()
            raise

    @property
    def runtime(self) -> SingleRuntime:
        """返回对话层运行时；高级嵌入与测试的装配期访问点。"""
        return self._runtime

    @property
    def roles(self) -> RoleManager:
        """返回角色域门面；高级嵌入与离线重建的装配期访问点。"""
        return self._roles

    def register_context_source(
        self, contributor: ContextContributor
    ) -> Callable[[], None]:
        """注册开发者拥有的长期上下文来源，返回撤销函数。"""
        register = getattr(self._context_builder, "register", None)
        if not callable(register):
            raise TypeError("context_builder 不支持长期来源注册")
        return register(contributor)

    def register_history_renderer(
        self,
        event_kind: str,
        renderer: Callable[[HistoryObservation], HistoryEntry],
        *,
        modality: str = "*",
    ) -> None:
        """为角色历史注册一个事件/感官渲染器；未知组合仍走 fallback。"""
        self._history_renderers.register(
            event_kind, renderer, modality=modality
        )

    def interface_api(self) -> InterfaceAPI:
        """创建接口层插件注册 API。"""
        return InterfaceAPI(
            events=EventStreamView(self.events), boundary=self._boundary
        )

    async def close(self, reason: str = "pipeline_closed") -> None:
        """先关闭对话 runtime，再关闭组合根拥有的 provider。

        插件 API 与预设资源由各自装配句柄管理；provider 没有 close 时跳过，
        close 同步或异步均可，重复关闭不会再次执行。
        """
        try:
            await self._runtime.close(reason)
        finally:
            try:
                self._role_store.close_checkpoints()
            finally:
                if not self._provider_closed:
                    close = getattr(self._llm_provider, "close", None)
                    if close is not None:
                        result = close()
                        if inspect.isawaitable(result):
                            await result
                    self._provider_closed = True
