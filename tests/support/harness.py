"""场景装配：只用框架公开接口搭一个小游戏，供功能测试与场景脚本共用。"""

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

from conversation.role.context.builder import ContextBuilder
from conversation.role.context.compaction import compact_characters
from conversation.role.context.sources import dialogue_sources
from conversation.role.context.state import RoleStateContributor
from conversation.graph import (
    ChannelRouting,
    EdgeSet,
    GraphTopology,
)
from conversation.role.protocols import LLMProvider, ResponseParse, ResultRouter
from conversation.role.provider.mock import MockProvider
from conversation.role.store.record_store import JsonRecordStore
from conversation.runtime import SingleRuntime
from pipeline import Pipeline, PresetStack, install_preset
from pipeline.channels import ChannelPlan
from tests.support.assets import load_role_cards, load_world
from tests.support.text_game import TextGame
from conversation.event_stream import EventStreamView
from conversation.role.types import ToolCall, ToolResult

ROOT = Path(__file__).resolve().parent.parent


class GameToolGateway:
    """场景用只读工具网关：只暴露角色视图与世界时间。"""

    def __init__(self, game: TextGame) -> None:
        """保存测试游戏实例。"""
        self._game = game

    async def execute(self, call: ToolCall, role_id: str) -> ToolResult:
        """执行只读场景工具。"""
        if call.name == "look":
            return ToolResult(
                call.call_id,
                True,
                {"view": self._game.get_role_view(role_id).data},
            )
        if call.name == "get_time":
            state = self._game.get_world_state()
            return ToolResult(
                call.call_id,
                True,
                {"day": state.get("day"), "time_of_day": state.get("time_of_day")},
            )
        return ToolResult(call.call_id, False, error="unknown_tool")


@dataclass
class Harness:
    """场景装配结果：管线、游戏、默认栈与共享组件。"""

    pipeline: Pipeline
    store: JsonRecordStore
    provider: LLMProvider
    stack: PresetStack
    game: TextGame
    events: EventStreamView
    graph: GraphTopology
    edges: EdgeSet
    cards: list
    routing: ChannelRouting


async def build(
    provider: LLMProvider | None = None,
    *,
    save_dir: str | Path,
    content_dir: str | Path | None = None,
    activation_overrides: dict[str, dict] | None = None,
    graph_edit: Callable[[ChannelPlan], None] | None = None,
    max_concurrent_turns: int = 4,
    decision_provider=None,
    memory_store=None,
    runtime_cls: type | None = None,
    response_parse: ResponseParse | None = None,
    result_router: ResultRouter | None = None,
) -> Harness:
    """按内容目录装配一个可直接运行的离线场景。"""
    root = (
        Path(content_dir)
        if content_dir is not None
        else ROOT / "content" / "village"
    )
    world = load_world(root)
    cards = load_role_cards(root)
    if activation_overrides:
        cards = [
            replace(
                card,
                plugin_config={
                    **card.plugin_config,
                    "activation": activation_overrides.get(
                        card.id, card.plugin_config.get("activation", {})
                    ),
                },
            )
            for card in cards
        ]

    builder = ContextBuilder(compactor=compact_characters)
    for contributor in dialogue_sources(world["lore"]):
        builder.register(contributor)
    builder.register(RoleStateContributor())

    channels = ChannelPlan.from_cards(cards)
    if graph_edit is not None:
        graph_edit(channels)

    graph = channels.topology
    game = TextGame(
        {card.id: card.name for card in cards}, world.get("initial_state")
    )
    provider = provider or MockProvider()
    store = JsonRecordStore(Path(save_dir) / "records.jsonl")
    pipeline = Pipeline(
        llm_provider=provider,
        context_builder=builder,
        record_store=store,
        game_input=game,
        game_output=game,
        topology=graph,
        tool_gateway=GameToolGateway(game),
        max_concurrent_turns=max_concurrent_turns,
        runtime_cls=runtime_cls or SingleRuntime,
        response_parse=response_parse,
        result_router=result_router,
    )
    stack = install_preset(
        pipeline,
        memory_store=memory_store,
        memory_view_provider=game.get_memory_view,
    )
    policy_api = stack.api
    if decision_provider is not None:
        from conversation.runtime.activation import install_decision_gate

        install_decision_gate(policy_api, decision_provider)

    routing = stack.routing
    if routing is None:
        routing = ChannelRouting(
            permissions=channels.permissions,
            audience=False,
            enforce_permissions=True,
        )
        routing.install(policy_api)
    else:
        routing.enable_permissions(channels.permissions)

    for card in cards:
        await pipeline.open_role(card)

    return Harness(
        pipeline=pipeline,
        store=store,
        provider=provider,
        stack=stack,
        game=game,
        events=EventStreamView(pipeline.events),
        graph=graph,
        edges=graph.edges,
        cards=cards,
        routing=routing,
    )
