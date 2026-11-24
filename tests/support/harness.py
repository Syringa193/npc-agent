"""场景装配：只用框架公开接口搭一个小游戏，供功能测试与场景脚本共用。"""

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

from conversation.role.context.builder import ContextBuilder
from conversation.role.context.contributors import default_contributors
from conversation.graph import EdgeSet, GraphTopology
from conversation.role.provider.base import LLMProvider
from conversation.role.provider.mock import MockProvider
from conversation.role import RoleProfile
from conversation.role.store import JsonRoleStore
from conversation.runtime import ConversationRuntime
from pipeline import Pipeline, PresetStack, install_preset
from pipeline.channels import ChannelPlan
from conversation.plugins.defaults.edge_permissions import EdgePermissionsPlugin
from tests.support.assets import load_role_cards, load_world
from tests.support.text_game import TextGame
from conversation.events import EventStream
from conversation.types import ToolCall, ToolResult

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
                call.call_id, True, {"view": self._game.get_role_view(role_id)}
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
    provider: LLMProvider
    stack: PresetStack
    game: TextGame
    events: EventStream
    graph: GraphTopology
    edges: EdgeSet
    cards: list
    edge_permissions: EdgePermissionsPlugin


async def build(
    provider: LLMProvider | None = None,
    *,
    save_dir: str | Path,
    content_dir: str | Path | None = None,
    intake_overrides: dict[str, dict] | None = None,
    graph_edit: Callable[[ChannelPlan], None] | None = None,
    max_concurrent_turns: int = 4,
    decision_provider=None,
    memory_store=None,
    runtime_cls: type | None = None,
) -> Harness:
    """按内容目录装配一个可直接运行的离线场景。"""
    root = (
        Path(content_dir)
        if content_dir is not None
        else ROOT / "content" / "village"
    )
    world = load_world(root)
    cards = load_role_cards(root)
    if intake_overrides:
        cards = [
            replace(
                card,
                plugin_config={
                    **card.plugin_config,
                    "intake": intake_overrides.get(
                        card.id, card.plugin_config.get("intake", {})
                    ),
                },
            )
            for card in cards
        ]

    builder = ContextBuilder()
    for contributor in default_contributors(world["lore"]):
        builder.register(contributor)

    channels = ChannelPlan.from_cards(cards)
    if graph_edit is not None:
        graph_edit(channels)

    graph = channels.topology
    game = TextGame(
        {card.id: card.name for card in cards}, world.get("initial_state")
    )
    provider = provider or MockProvider()
    pipeline = Pipeline(
        llm_provider=provider,
        context_builder=builder,
        role_store=JsonRoleStore(Path(save_dir)),
        game_input=game,
        game_output=game,
        topology=graph,
        tool_gateway=GameToolGateway(game),
        max_concurrent_turns=max_concurrent_turns,
        runtime_cls=runtime_cls or ConversationRuntime,
    )
    stack = install_preset(pipeline, memory_store=memory_store)
    policy_api = stack.api
    if decision_provider is not None:
        from conversation.plugins.defaults.decision import install_decision_gates

        install_decision_gates(policy_api, decision_provider)

    for card in cards:
        await pipeline.open_role(RoleProfile.from_card(card))

    edge_permissions = EdgePermissionsPlugin(
        permissions=channels.permissions
    )
    edge_permissions.install(policy_api)
    return Harness(
        pipeline=pipeline,
        provider=provider,
        stack=stack,
        game=game,
        events=pipeline.events,
        graph=graph,
        edges=graph.edges,
        cards=cards,
        edge_permissions=edge_permissions,
    )
