"""系统组合根：组合 inbound、outbound 与对话层，不干涉对话层内部。

外部只通过少数端口给 runtime 传话（submit/submit_batch）并接收结果；
graph/scheduler/role 的创建与协作全部封在 ConversationRuntime 内部。
Pipeline 只负责把适配器端口、模型、上下文组装器与存储接起来。
"""

from __future__ import annotations

from npc_agent.conversation.graph.topology import GraphTopology
from npc_agent.conversation.plugins.tool_registry import ToolRegistry
from npc_agent.conversation.role.context.builder import ContextBuilder
from npc_agent.conversation.role.profile import RoleProfile
from npc_agent.conversation.role.provider.base import LLMProvider
from npc_agent.conversation.role.role import Role
from npc_agent.conversation.role.store.contracts import RoleStore
from npc_agent.conversation.runtime.runtime import ConversationRuntime
from npc_agent.inbound.ports import GameInputPort
from npc_agent.interfaces import BoundaryHooks, InterfaceAPI
from npc_agent.outbound.dispatcher import ActionDispatcher
from npc_agent.outbound.ports import GameOutputPort
from npc_agent.shared.internal_effect import InternalEffect
from npc_agent.shared.events import EventStream
from npc_agent.shared.inputs import InboundEvent
from npc_agent.shared.tool_contracts import ToolGateway
from npc_agent.shared.turn import TurnResult


class Pipeline:
    def __init__(
        self,
        llm_provider: LLMProvider,
        context_builder: ContextBuilder,
        role_store: RoleStore,
        game_input: GameInputPort,
        game_output: GameOutputPort,
        *,
        tool_registry: ToolRegistry | None = None,
        max_concurrent_llm_requests: int = 4,
        llm_timeout_seconds: float | None = 20.0,
        topology: GraphTopology | None = None,
        tool_gateway: ToolGateway | None = None,
        max_wavefront_steps: int = 24,
        max_turns_per_role: int = 0,
        max_initiate_per_role: int = 0,
        graph_builders: list | None = None,
    ) -> None:
        self.events = EventStream()
        self.boundary = BoundaryHooks()
        self.dispatcher = ActionDispatcher(
            game_output=game_output,
            boundary=self.boundary,
            events=self.events,
        )
        self.tools = tool_registry or ToolRegistry()
        self.runtime = ConversationRuntime(
            sink=self.dispatcher,
            events=self.events,
            boundary=self.boundary,
            game_input=game_input,
            provider=llm_provider,
            builder=context_builder,
            store=role_store,
            tools=self.tools,
            tool_gateway=tool_gateway or self.tools,
            llm_timeout_seconds=llm_timeout_seconds,
            topology=topology,
            max_concurrent_llm_requests=max_concurrent_llm_requests,
            max_wavefront_steps=max_wavefront_steps,
            max_turns_per_role=max_turns_per_role,
            max_initiate_per_role=max_initiate_per_role,
            graph_builders=graph_builders,
        )

    # -- 插件装配 --------------------------------------------------------
    def make_api(self):
        return self.runtime.plugins.api()

    def make_role_hooks_api(self):
        return self.runtime.make_role_hooks_api()

    def interface_api(self) -> InterfaceAPI:
        return InterfaceAPI(events=self.events, boundary=self.boundary)

    # -- 外部传话 --------------------------------------------------------
    async def submit(self, event: InboundEvent) -> TurnResult | None:
        return await self.runtime.submit(event)

    async def submit_batch(
        self, events: list[InboundEvent]
    ) -> list[TurnResult | None]:
        return await self.runtime.submit_batch(events)

    def register_inbound_handler(self, event_type: type, handler) -> None:
        self.runtime.register_inbound_handler(event_type, handler)

    async def open_role(self, profile: RoleProfile) -> Role:
        return await self.runtime.open_role(profile)

    async def apply_internal_effect(self, effect: InternalEffect) -> bool:
        return await self.runtime.apply_internal_effect(effect)

    async def initiate(self, role_id: str, goal: str) -> TurnResult | None:
        return await self.runtime.initiate(role_id, goal)

    async def wait_idle(self) -> None:
        await self.runtime.wait_idle()

    def snapshot(self) -> dict:
        return {
            **self.runtime.snapshot(),
            "plugins": self.runtime.plugins.capabilities(),
        }
