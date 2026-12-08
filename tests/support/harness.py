"""场景装配：只用框架公开接口搭一个小游戏，供功能测试与场景脚本共用。"""

from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from conversation.role.context.builder import ContextBuilder
from conversation.role.context.compaction import compact_characters
from conversation.role.context.sources import dialogue_sources
from conversation.role.context.sources import RoleStateContributor
from conversation.role.protocols import (
    ProviderProtocol,
    ResponseParser,
    ResultRouter,
)
from tests.support.mock_provider import MockProvider
from conversation.role.store.record_store import JsonRecordStore
from conversation.runtime import SingleRuntime
from pipeline import Pipeline, PresetStack, install_preset
from pipeline.channels import ChannelPlan, apply_channel_plan
from tests.support.assets import (
    channel_plan_from_cards,
    load_role_cards,
    load_role_configs,
    load_world,
)
from examples.lorebook import (
    LorebookPlugin,
    MemoryContributor,
    MemoryStore,
    install_lorebook,
)
from tests.support.text_game import TextGame
from conversation.types import EventStreamView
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

    def schemas(self, names=None) -> list[dict]:
        """返回场景只读工具的函数 schema。"""
        available = {
            "look": {
                "description": "查看角色周围的环境。",
                "parameters": {"type": "object", "properties": {}},
            },
            "get_time": {
                "description": "查看当前游戏时间。",
                "parameters": {"type": "object", "properties": {}},
            },
        }
        selected = available.keys() if names is None else names
        return [
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": available[name]["description"],
                    "parameters": available[name]["parameters"],
                },
            }
            for name in sorted(selected)
            if name in available
        ]


@dataclass
class Harness:
    """场景装配结果：管线、游戏、默认栈与共享组件。"""

    pipeline: Pipeline
    store: JsonRecordStore
    provider: ProviderProtocol
    stack: PresetStack
    game: TextGame
    events: EventStreamView
    cards: list
    configs: dict
    memory: MemoryStore
    lorebook: LorebookPlugin | None = None


async def build(
    provider: ProviderProtocol | None = None,
    *,
    save_dir: str | Path,
    content_dir: str | Path | None = None,
    activation_overrides: dict[str, dict] | None = None,
    graph_edit: Callable[[ChannelPlan], None] | None = None,
    max_concurrent_turns: int = 4,
    memory_store=None,
    runtime_cls: type | None = None,
    response_parser: ResponseParser | None = None,
    result_router: ResultRouter | None = None,
    role_write_policy=None,
    usage_pricer=None,
    max_queued_turns: int | None = None,
    queue_policy: str = "discard",
    queue_timeout_seconds: float | None = None,
    lorebook_plugin: bool = False,
) -> Harness:
    """按内容目录装配一个可直接运行的离线场景。"""
    root = (
        Path(content_dir)
        if content_dir is not None
        else ROOT / "content" / "village"
    )
    world = load_world(root)
    cards = load_role_cards(root)
    configs = load_role_configs(root)
    if activation_overrides:
        for role_id, config in configs.items():
            plugin = dict(config.get("plugin") or {})
            plugin["activation"] = activation_overrides.get(
                role_id, plugin.get("activation", {})
            )
            config["plugin"] = plugin

    builder = ContextBuilder(compactor=compact_characters)
    for contributor in dialogue_sources(world["lore"]):
        builder.register(contributor)
    builder.register(RoleStateContributor())

    channels = channel_plan_from_cards(cards, configs)
    if graph_edit is not None:
        graph_edit(channels)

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
        tool_gateway=GameToolGateway(game),
        max_concurrent_turns=max_concurrent_turns,
        runtime_cls=runtime_cls or SingleRuntime,
        response_parser=response_parser,
        result_router=result_router,
        role_write_policy=role_write_policy,
        recovery_cache_path=Path(save_dir) / "recovery-cache.json",
        usage_pricer=usage_pricer,
        max_queued_turns=max_queued_turns,
        queue_policy=queue_policy,
        queue_timeout_seconds=queue_timeout_seconds,
    )
    stack = install_preset(pipeline)
    pipeline.enable_channel_permissions(channels.permissions)
    await apply_channel_plan(pipeline, channels)
    memory = memory_store or MemoryStore()
    lorebook = None
    if lorebook_plugin:
        lorebook = install_lorebook(
            pipeline,
            store=memory,
            view_provider=game.get_memory_view,
        )
    else:
        pipeline.register_context_source(
            MemoryContributor(memory, view_provider=game.get_memory_view)
        )

    for card in cards:
        await pipeline.open_role(card, configs=configs.get(card.id) or {})

    return Harness(
        pipeline=pipeline,
        store=store,
        provider=provider,
        stack=stack,
        game=game,
        events=EventStreamView(pipeline.events),
        cards=cards,
        configs=configs,
        memory=memory,
        lorebook=lorebook,
    )
