"""场景装配：不依赖 tests/，只用框架公开接口搭一个小游戏。"""

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

from npc_agent.content import load_role_cards, load_world
from npc_agent.conversation.role.context.builder import ContextBuilder
from npc_agent.conversation.role.context.contributors import default_contributors
from npc_agent.conversation.graph import EdgeSet, GraphTopology
from npc_agent.conversation.role.provider.base import LLMProvider
from npc_agent.conversation.role.provider.mock import MockProvider
from npc_agent.conversation.role import RoleProfile
from npc_agent.conversation.role.manager import RoleManager
from npc_agent.conversation.role.store import JsonRoleStore
from npc_agent.pipeline import Pipeline
from npc_agent.conversation.plugins.reference.activation import install_activation_gate
from npc_agent.conversation.plugins.reference.influence import (
    Channels,
    InfluencePlugin,
    edges_from_permissions,
    permissions_from_cards,
)
from npc_agent.shared.actions import Emote, MoveTo
from npc_agent.shared.events import EventStream
from npc_agent.shared.tool_contracts import ToolCall, ToolResult
from npc_agent.text_game import TextGame

ROOT = Path(__file__).resolve().parent.parent


class GameToolGateway:
    """场景用只读工具网关：只暴露角色视图与世界时间。"""

    def __init__(self, game: TextGame) -> None:
        self._game = game

    async def execute(self, call: ToolCall, role_id: str) -> ToolResult:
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
    pipeline: Pipeline
    game: TextGame
    roles: RoleManager
    events: EventStream
    graph: GraphTopology
    edges: EdgeSet
    cards: list
    influence: InfluencePlugin


async def build(
    provider: LLMProvider | None = None,
    *,
    save_dir: str | Path,
    content_dir: str | Path | None = None,
    activation_overrides: dict[str, dict] | None = None,
    graph_edit: Callable[[Channels], None] | None = None,
    max_wavefront_steps: int = 24,
    max_turns_per_role: int = 0,
    decision_provider=None,
) -> Harness:
    root = Path(content_dir) if content_dir is not None else ROOT / "content"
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

    builder = ContextBuilder()
    for contributor in default_contributors(world["lore"]):
        builder.register(contributor)

    permissions = permissions_from_cards(cards)
    edges = edges_from_permissions(permissions)
    if graph_edit is not None:
        graph_edit(Channels(edges, permissions))

    graph = GraphTopology(edges=edges)
    game = TextGame(
        {card.id: card.name for card in cards}, world.get("initial_state")
    )
    pipeline = Pipeline(
        llm_provider=provider or MockProvider(),
        context_builder=builder,
        role_store=JsonRoleStore(Path(save_dir)),
        game_input=game,
        game_output=game,
        topology=graph,
        tool_gateway=GameToolGateway(game),
        max_wavefront_steps=max_wavefront_steps,
        max_turns_per_role=max_turns_per_role,
    )
    roles = pipeline.runtime.roles
    policy_api = pipeline.make_api()
    # 核心动作注册表默认空；参考动作由装配方注册。
    policy_api.register_action("emote", Emote)
    policy_api.register_action("move_to", MoveTo)
    install_activation_gate(policy_api)
    if decision_provider is not None:
        from npc_agent.conversation.plugins.reference.decision import install_decision_gates

        install_decision_gates(policy_api, decision_provider)

    for card in cards:
        await pipeline.open_role(RoleProfile.from_card(card))

    plugin = InfluencePlugin(
        roles=roles,
        events=pipeline.events,
        runtime=pipeline.runtime,
        permissions=permissions,
    )
    plugin.install(policy_api)
    return Harness(
        pipeline=pipeline,
        game=game,
        roles=roles,
        events=pipeline.events,
        graph=graph,
        edges=edges,
        cards=cards,
        influence=plugin,
    )