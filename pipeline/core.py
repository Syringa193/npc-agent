"""系统组合根：组合 inbound、outbound 与对话层，不干涉对话层内部。

外部只通过门面方法给 runtime 传话（perceive_role/submit/initiate_role 等）并
接收结果。角色服务的配方、共享注册表与工厂都在这里装配：runtime 只接收
现成的 RoleManager 与注册表，不再知道 RoleServices 的内部形状。
"""

from __future__ import annotations

from collections.abc import Callable

from conversation.actions import ActionRegistry, default_action_registry
from conversation.events import EventStream
from conversation.graph.topology import GraphTopology
from conversation.plugins.tool_registry import ToolRegistry
from conversation.role.context.builder import ContextBuilder
from conversation.role.hooks import RoleHookAPI, RoleHooks
from conversation.role.manager import RoleManager
from conversation.role.profile import RoleProfile
from conversation.role.provider.base import LLMProvider
from conversation.role.services import RoleServices
from conversation.role.store.contracts import RoleRecord, RoleStore
from conversation.role.types import RoleCard, RoleView
from conversation.runtime import ConversationRuntime
from conversation.types import (
    REACT,
    Effect,
    EffectReceipt,
    EffectRegistry,
    HistoryEntry,
    ToolGateway,
    TurnResult,
)
from inbound.input_port import GameInputPort
from interfaces import BoundaryHooks, InterfaceAPI
from outbound.dispatcher import ActionDispatcher
from outbound.output_port import GameOutputPort


class Pipeline:
    """系统组合根：连接输入/输出适配器与对话层，不干涉对话语义。"""

    def __init__(
        self,
        llm_provider: LLMProvider,
        context_builder: ContextBuilder,
        role_store: RoleStore,
        game_input: GameInputPort | None,
        game_output: GameOutputPort,
        *,
        tool_registry: ToolRegistry | None = None,
        max_concurrent_turns: int = 4,
        llm_timeout_seconds: float | None = 20.0,
        topology: GraphTopology | None = None,
        tool_gateway: ToolGateway | None = None,
        runtime_cls: type[ConversationRuntime] = ConversationRuntime,
    ) -> None:
        """创建共享注册表、角色管理器、边界钩子与对话层 runtime。"""
        self.events = EventStream()
        self.boundary = BoundaryHooks()
        self.dispatcher = ActionDispatcher(
            game_output=game_output,
            boundary=self.boundary,
            events=self.events,
        )
        self.tools = tool_registry or ToolRegistry()
        self.effects = EffectRegistry()
        self.actions: ActionRegistry = default_action_registry()
        self.context_builder = context_builder
        self.roles = RoleManager(role_store)

        gateway = tool_gateway or self.tools
        self.roles.set_services_factory(
            lambda role: RoleServices(
                context=context_builder,
                provider=llm_provider,
                store=role_store,
                hooks=RoleHooks(parent=self.roles.global_hooks),
                events=self.events,
                effects=self.effects,
                actions=self.actions,
                role_view_provider=(
                    game_input.get_role_view
                    if game_input is not None
                    else lambda role_id: None
                ),
                tool_gateway=gateway,
                tool_schema_provider=(
                    self.tools if gateway is self.tools else None
                ),
                llm_timeout_seconds=llm_timeout_seconds,
            )
        )

        self.runtime = runtime_cls(
            output_sink=self.dispatcher,
            events=self.events,
            roles=self.roles,
            effects=self.effects,
            action_registry=self.actions,
            tool_registry=self.tools,
            game_input=game_input,
            state_update_handler=getattr(game_input, "apply_state_update", None),
            topology=topology,
            max_concurrent_turns=max_concurrent_turns,
            inbound_gate=self.boundary.event_received,
            inbound_middleware=self.boundary.inbound,
        )

    # -- 插件装配 --------------------------------------------------------
    def make_api(self):
        """创建表层插件注册 API。"""
        return self.runtime.plugins.api()

    def make_role_hooks_api(self) -> RoleHookAPI:
        """创建绑定全局角色钩子的注册 API。"""
        return RoleHookAPI(
            self.roles.global_hooks, builder=self.context_builder
        )

    def interface_api(self) -> InterfaceAPI:
        """创建接口层插件注册 API。"""
        return InterfaceAPI(events=self.events, boundary=self.boundary)

    # -- 外部传话（event = 门面方法）-------------------------------------
    async def submit(self, event) -> TurnResult | None:
        """提交一个外部信号（PerceivedEvent / StateUpdate）。"""
        return await self.runtime.submit(event)

    async def submit_batch(self, events: list) -> list[TurnResult | None]:
        """提交一批外部信号并保持顺序。"""
        return await self.runtime.submit_batch(events)

    async def perceive_role(
        self,
        role_id: str,
        payload: dict | None = None,
        *,
        source_id: str | None = None,
        intent: str = REACT,
        can_activate: bool = True,
        meta: dict | None = None,
    ) -> TurnResult | None:
        """把开放感知载荷交给角色。"""
        return await self.runtime.perceive_role(
            role_id,
            payload,
            source_id=source_id,
            intent=intent,
            can_activate=can_activate,
            meta=meta,
        )

    async def open_role(
        self, profile: RoleProfile | RoleCard
    ) -> RoleView:
        """打开角色并返回只读视图快照。"""
        return await self.runtime.open_role(profile)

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
        """投递一条效果（可信入口）并返回受理回执。"""
        return await self.runtime.deliver_effect(effect)

    async def initiate_role(
        self, role_id: str, goal: str, *, meta: dict | None = None
    ) -> TurnResult | None:
        """让角色尝试主动发起一次回合。"""
        return await self.runtime.initiate_role(role_id, goal, meta=meta)

    async def wait_idle(self) -> None:
        """等待对话层全部工作结束。"""
        await self.runtime.wait_idle()

    def register_inbound_handler(
        self, event_type: type, handler: Callable
    ) -> Callable[[], None]:
        """注册自定义入站信号处理器，返回撤销函数。"""
        return self.runtime.register_inbound_handler(event_type, handler)

    # -- 只读查询 --------------------------------------------------------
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

    def get_saved_role(self, role_id: str) -> RoleRecord:
        """从存档读取角色记录。"""
        return self.runtime.get_saved_role(role_id)

    def snapshot(self) -> dict:
        """返回 runtime 与插件能力的观测快照。"""
        return {
            **self.runtime.snapshot(),
            "plugins": self.runtime.plugins.capabilities(),
        }
