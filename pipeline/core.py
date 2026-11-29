"""系统组合根：组合 inbound、outbound 与对话层，不干涉对话层内部。

外部只通过门面方法给 runtime 传话（perceive_role/submit/deliver_effect 等）并
接收结果。角色服务的配方、共享注册表与工厂都在这里装配：runtime 只接收
现成的 RoleManager 与注册表，不再知道 RoleServices 的内部形状。
"""

from __future__ import annotations

import inspect
from collections.abc import Callable

from conversation.actions import ActionRegistry, default_action_registry
from conversation.effects import EffectRegistry
from conversation.event_stream import EventStream, EventStreamView
from conversation.graph.topology import GraphTopology
from conversation.plugins.api import PluginAPI
from conversation.tool_registry import ToolRegistry
from conversation.role.hooks import RoleHookAPI
from conversation.role.manager import RoleManager
from conversation.role.protocols import (
    ContextPipeline,
    LLMProvider,
    ResponseParse,
    ResultRouter,
    ToolGateway,
)
from conversation.role.services import RoleServices
from conversation.role.types import (
    HistoryEntry,
    Record,
    RecordStore,
    RoleCard,
    RoleView,
    default_role_update_registry,
)
from conversation.runtime import SingleRuntime
from conversation.types import (
    Activation,
    Effect,
    EffectReceipt,
    PerceivedEvent,
    StateUpdate,
    TurnResult,
)
from inbound.input_port import GameInputPort
from interfaces import BoundaryHooks, InterfaceAPI
from outbound.dispatcher import ActionDispatcher
from outbound.output_port import GameOutputPort


class Pipeline:
    """系统组合根：装配共享注册表、角色服务与 runtime，只做薄转发。

    Pipeline 不解释剧情或世界语义，也不返回活 Role；外部统一通过门面方法传话，
    具体准入、提交和交付仍由 SingleRuntime 负责。
    """

    def __init__(
        self,
        llm_provider: LLMProvider,
        context_builder: ContextPipeline,
        record_store: RecordStore,
        game_input: GameInputPort | None,
        game_output: GameOutputPort,
        *,
        tool_registry: ToolRegistry | None = None,
        max_concurrent_turns: int = 4,
        llm_timeout_seconds: float | None = 20.0,
        topology: GraphTopology | None = None,
        tool_gateway: ToolGateway | None = None,
        runtime_cls: type[SingleRuntime] = SingleRuntime,
        response_parse: ResponseParse | None = None,
        result_router: ResultRouter | None = None,
    ) -> None:
        """创建共享注册表、角色管理器、边界钩子与对话层 runtime。

        action/effect/tool/role-update 注册表由全角色共享；每个角色通过工厂创建
        独立 RoleServices 和 hooks。response_parse/result_router 由装配期注入，
        自定义 tool gateway 不自动获得 ToolRegistry 的 schema，只有默认 gateway
        才同时作为 schema provider。
        """
        self.events = EventStream()
        self.records = record_store
        self.boundary = BoundaryHooks()
        self.dispatcher = ActionDispatcher(
            game_output=game_output,
            boundary=self.boundary,
            events=self.events,
            records=record_store,
        )
        self.tools = tool_registry if tool_registry is not None else ToolRegistry()
        self.effects = EffectRegistry()
        self.role_updates = default_role_update_registry()
        self.actions: ActionRegistry = default_action_registry()
        self.context_builder = context_builder
        self._llm_provider = llm_provider
        self._provider_closed = False
        self.roles = RoleManager(record_store)

        gateway = tool_gateway if tool_gateway is not None else self.tools
        self.roles.set_services_factory(
            lambda role_id: RoleServices(
                context=context_builder,
                provider=llm_provider,
                records=record_store,
                hooks=self.roles.new_hooks(),
                events=self.events,
                effects=self.effects,
                actions=self.actions,
                role_updates=self.role_updates,
                game_view_provider=(
                    game_input.get_role_view
                    if game_input is not None
                    else lambda role_id: None
                ),
                tool_gateway=gateway,
                tool_schema_provider=(
                    self.tools if gateway is self.tools else None
                ),
                llm_timeout_seconds=llm_timeout_seconds,
                response_parse=response_parse,
                result_router=result_router,
            )
        )

        self.runtime = runtime_cls(
            output_sink=self.dispatcher,
            events=self.events,
            records=record_store,
            roles=self.roles,
            effects=self.effects,
            action_registry=self.actions,
            role_updates=self.role_updates,
            tool_registry=self.tools,
            game_input=game_input,
            state_update_handler=getattr(game_input, "apply_state_update", None),
            topology=topology,
            max_concurrent_turns=max_concurrent_turns,
            inbound_gate=self.boundary.event_received,
            inbound_middleware=self.boundary.inbound,
        )

    # -- 插件装配 --------------------------------------------------------
    def make_api(self) -> PluginAPI:
        """创建表层插件注册 API。"""
        return self.runtime.plugins.api()

    def make_role_hooks_api(self) -> RoleHookAPI:
        """创建绑定全局角色钩子的注册 API。"""
        return RoleHookAPI(
            self.roles.global_hooks, builder=self.context_builder
        )

    def interface_api(self) -> InterfaceAPI:
        """创建接口层插件注册 API。"""
        return InterfaceAPI(
            events=EventStreamView(self.events), boundary=self.boundary
        )

    def register_inbound_handler(
        self, event_type: type, handler: Callable
    ) -> Callable[[], None]:
        """注册自定义入站信号处理器，返回撤销函数。"""
        return self.runtime.register_inbound_handler(event_type, handler)

    # -- 外部传话（event = 门面方法）-------------------------------------
    async def submit(
        self, event: PerceivedEvent | StateUpdate
    ) -> TurnResult | None:
        """提交一个外部信号（PerceivedEvent / StateUpdate）。"""
        return await self.runtime.submit(event)

    async def submit_batch(
        self, events: list[PerceivedEvent | StateUpdate]
    ) -> list[TurnResult | None]:
        """按输入顺序提交外部信号，但不串行化角色执行。

        批次只保证门面调用顺序，不创建批次屏障；StateUpdate 与 PerceivedEvent
        仍走各自边界路径，角色之间默认并行。
        """
        return await self.runtime.submit_batch(events)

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
        """把开放感知载荷交给角色。"""
        return await self.runtime.perceive_role(
            role_id,
            payload,
            source_id=source_id,
            message_role=message_role,
            activation=activation,
            meta=meta,
        )

    async def open_role(self, card: RoleCard) -> RoleView:
        """打开角色并返回只读视图快照。"""
        return await self.runtime.open_role(card)

    async def close_role(self, role_id: str, reason: str = "") -> None:
        """关闭角色（先取消工作再归档）。"""
        await self.runtime.close_role(role_id, reason)

    async def update_edge(
        self,
        source_id: str,
        target_id: str,
        config: dict | None = None,
        reason: str = "",
    ) -> None:
        """增删拓扑边；config=None 表示删除。"""
        await self.runtime.update_edge(source_id, target_id, config, reason)

    async def cancel_role(
        self, role_id: str, reason: str = "canceled"
    ) -> None:
        """取消角色在途（提交前）与排队工作。"""
        await self.runtime.cancel_role(role_id, reason)

    async def deliver_effect(self, effect: Effect) -> EffectReceipt:
        """通过唯一 effect 入口投递可信命令，并返回受理回执。

        accepted 只表示目标 handler 受理，不保证激活或完成回合；自目标在投递
        入口拒绝，Turn 内发送使用 runtime 的 wait=False 路径避免跨回合同步阻塞。
        """
        return await self.runtime.deliver_effect(effect)

    # -- 只读查询 --------------------------------------------------------
    def update_role_card(self, role_id: str, updates: dict) -> tuple[str, ...] | None:
        """通过角色域统一提交卡更新。"""
        return self.runtime.update_role_card(role_id, updates)

    def get_role_view(self, role_id: str) -> RoleView | None:
        """返回角色只读视图。"""
        return self.runtime.get_role_view(role_id)

    def get_role_history(
        self, role_id: str, limit: int | None = None
    ) -> tuple[HistoryEntry, ...] | None:
        """返回角色历史快照。"""
        return self.runtime.get_role_history(role_id, limit)

    def list_role_ids(self) -> tuple[str, ...]:
        """返回已打开角色 id。"""
        return self.runtime.list_role_ids()

    def get_role_records(self, role_id: str) -> list[Record]:
        """返回一个角色的权威记录流。"""
        return self.runtime.get_role_records(role_id)

    def snapshot(self) -> dict:
        """返回 runtime 与插件能力的观测快照。"""
        return {
            **self.runtime.snapshot(),
            "plugins": self.runtime.plugins.capabilities(),
        }

    async def wait_idle(self) -> None:
        """等待对话层全部工作结束。"""
        await self.runtime.wait_idle()

    async def close(self, reason: str = "pipeline_closed") -> None:
        """先关闭对话 runtime，再关闭组合根拥有的 provider。

        插件 API 与预设资源由各自装配句柄管理；provider 没有 close 时跳过，
        close 同步或异步均可，重复关闭不会再次执行。
        """
        try:
            await self.runtime.close(reason)
        finally:
            if not self._provider_closed:
                close = getattr(self._llm_provider, "close", None)
                if close is not None:
                    result = close()
                    if inspect.isawaitable(result):
                        await result
                self._provider_closed = True
