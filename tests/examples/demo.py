"""最小可执行 demo：石炉村，两个角色，控制台模拟游戏引擎。

用法（在仓库根目录）：
    python -m tests.examples.demo                              # MockProvider，无需 key
    python -m tests.examples.demo --plugin tests/examples/plugins/example_hooks.py
    python -m tests.examples.demo --provider openai           # 真实模型，环境变量配置：
        NPC_LLM_BASE_URL / NPC_LLM_API_KEY / NPC_LLM_MODEL
        云端示例：base_url=https://api.deepseek.com/v1  model=deepseek-chat
        本地示例：base_url=http://localhost:11434/v1  api_key=ollama  model=qwen3:4b

命令：
    /talk <role_id>   切换对话对象（blacksmith / elder）
    /wave            向"村庄"组广播挥手 —— 组路由 + 并行响应演示
    /notice <0-1> <事件>  向"村庄"组广播环境事件，由 graph 准入 + activation 粗筛
    /state           打印当前世界状态
    /runtime         打印图（节点 + 边）与调度状态
    /graph           打印影响图（谁能改谁、作用域、是否知情）
    /tools <role>    查看角色的工具白名单
    /quit            退出（普通对话是串行的，符合“后句依赖前句”）
"""

import argparse
import asyncio
import json
import logging
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REPO_ROOT = ROOT.parent.parent
# 兼容 `python tests/examples/demo.py` 直接运行；`python -m tests.examples.demo` 不需要。
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from conversation.role.agent.tools import ToolRegistry
from conversation.role import RoleCard
from conversation.role.context.builder import ContextBuilder
from conversation.role.context.compaction import compact_characters
from conversation.role.context.sources import dialogue_sources
from conversation.role.protocols import ProviderProtocol
from tests.support.mock_provider import MockProvider
from conversation.role.store.record_store import JsonRecordStore
from inbound import BroadcastAdapter, EngineEvent, group_resolver
from pipeline import GameSession, build_game_session
from pipeline.channels import apply_channel_plan
from pipeline.loader import PluginLoader
from tests.support.assets import (
    channel_plan_from_cards,
    load_role_cards,
    load_role_configs,
    load_world,
)
from tests.support.game_adapters import TextGameAdapter
from tests.support.text_game import TextGame
from conversation.role.types import ToolCompleted, ToolResult
from conversation.types import Activation
from conversation.turn_events import (
    InboundEventDropped,
    ActivationDecided,
)


def make_provider(kind: str) -> ProviderProtocol:
    """按命令行选择离线 Mock 或环境变量配置的真实模型。"""
    if kind == "mock":
        return MockProvider()
    from conversation.role.provider.openai import OpenAICompatProvider
    from conversation.role.provider.retry import RetryingProvider

    base_url = os.environ.get("NPC_LLM_BASE_URL")
    api_key = os.environ.get("NPC_LLM_API_KEY")
    model = os.environ.get("NPC_LLM_MODEL")
    if not (base_url and api_key and model):
        raise SystemExit(
            "openai provider 需要环境变量 NPC_LLM_BASE_URL / NPC_LLM_API_KEY / NPC_LLM_MODEL"
        )
    return RetryingProvider(
        OpenAICompatProvider(base_url=base_url, api_key=api_key, model=model)
    )


async def repl(
    session: GameSession,
    game: TextGame,
    cards: list[RoleCard],
    start_role_id: str,
) -> None:
    """运行控制台交互循环。"""
    current_role_id = start_role_id
    role_names = {card.id: card.name for card in cards}
    print(
        "命令: /talk <role_id> | /wave | /notice <显著度> <事件> | "
        "/tools <role> | /state | /runtime | /graph | /quit"
    )
    print(f"当前对话对象: {role_names[current_role_id]} ({current_role_id})\n")
    while True:
        try:
            line = (await asyncio.to_thread(input, "你> ")).strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not line:
            continue
        if line == "/quit":
            break
        if line.startswith("/talk "):
            target = line.split(maxsplit=1)[1].strip()
            if target in role_names:
                current_role_id = target
                print(f"已切换对话对象: {role_names[current_role_id]}")
            else:
                print(f"没有这个角色，可选: {', '.join(role_names)}")
            continue
        if line == "/wave":
            # 统一引擎事件入口：受众解析、输入适配与并行提交由会话编排
            await session.submit_engine_event(
                EngineEvent(
                    source_id="player",
                    audience="village",
                    payload={"text": "*玩家向大家挥手*"},
                    message_role="user",
                    activation=Activation.FORCE,
                )
            )
            continue
        if line.startswith("/notice "):
            # 环境事件：所有 NPC 各自感知，是否开口由各自的激活策略决定
            rest = line.split(maxsplit=1)[1].strip()
            parts = rest.split(maxsplit=1)
            if len(parts) < 2:
                print("用法: /notice <显著度 0-1> <事件描述>，例如 /notice 0.9 广场上有人大喊：有贼！")
                continue
            try:
                salience = max(0.0, min(1.0, float(parts[0])))
            except ValueError:
                print("显著度必须是 0-1 的数字")
                continue
            # 环境事件通过同一入口广播，是否开口由激活策略决定
            notice = EngineEvent(
                source_id="world",
                audience="village",
                payload={
                    "kind": "world_change",
                    "text": parts[1],
                    "salience": salience,
                },
                activation=Activation.AUTO,
            )
            await session.submit_engine_event(notice)
            continue
        if line == "/state":
            print(json.dumps(game.get_world_state(), ensure_ascii=False, indent=2))
            continue
        if line == "/runtime":
            print(json.dumps(session.snapshot(), ensure_ascii=False, indent=2))
            continue
        if line == "/graph":
            print(json.dumps(session.snapshot()["graph"], ensure_ascii=False, indent=2))
            continue
        if line.startswith("/tools "):
            target = line.split(maxsplit=1)[1].strip()
            view = session.get_role_view(target)
            if view is None:
                print("没有这个角色，可选: " + ", ".join(role_names))
                continue
            allowed = (view.configs.get("tool") or {}).get("allowed", ())
            print(
                "工具: 全部开放"
                if allowed == "*"
                else "工具: " + (", ".join(sorted(allowed)) or "（无）")
            )
            continue
        # 普通对话：串行（同一角色的后句依赖前句）
        await session.submit_engine_event(
            EngineEvent(
                source_id="player",
                audience=current_role_id,
                payload={"text": line},
                message_role="user",
                activation=Activation.FORCE,
            )
        )


async def main() -> None:
    """解析参数、装配石炉村并进入 REPL。"""
    parser = argparse.ArgumentParser(description="NPC agent 骨架 demo")
    parser.add_argument("--provider", choices=["mock", "openai"], default="mock")
    parser.add_argument("--content", default=str(ROOT.parent / "content" / "village"))
    parser.add_argument("--saves", default=str(ROOT / "saves"))
    parser.add_argument("--role", default=None, help="初始对话对象 id")
    parser.add_argument(
        "--plugin",
        default=None,
        help="插件文件路径（setup(api)；role 插件声明 PLUGIN_KIND='role'）",
    )
    parser.add_argument("--plugins-dir", default=None, help="插件目录（*.py，暴露 setup(api)）")
    parser.add_argument("--quiet", action="store_true", help="隐藏上下文观测日志")
    args = parser.parse_args()

    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except Exception:
                pass
    logging.basicConfig(
        level=logging.WARNING if args.quiet else logging.INFO,
        format="%(levelname)s %(name)s | %(message)s",
    )

    world = load_world(Path(args.content))
    cards = load_role_cards(Path(args.content))
    configs = load_role_configs(Path(args.content))
    if not cards:
        raise SystemExit("tests/content/village/roles 下没有角色卡")

    game = TextGame({card.id: card.name for card in cards}, world.get("initial_state"))
    role_names = {card.id: card.name for card in cards}

    async def on_admitted(event: ActivationDecided) -> None:
        """打印触发准入结果。"""
        mark = "✓" if event.activated else "×"
        print(
            f"  [激活 {mark}] "
            f"{role_names.get(event.role_id, event.role_id)}: {event.reason}"
        )

    async def on_dropped(event: InboundEventDropped) -> None:
        """打印事件被丢弃的原因。"""
        print(
            f"  [丢弃] "
            f"{role_names.get(event.role_id, event.role_id)}: {event.reason}"
        )

    async def on_tool(event: ToolCompleted) -> None:
        """打印工具调用结果。"""
        mark = "✓" if event.result.ok else "×"
        print(
            f"  [工具 {mark}] "
            f"{role_names.get(event.role_id, event.role_id)}: {event.call.name}"
        )

    context_builder = ContextBuilder(compactor=compact_characters)
    for contributor in dialogue_sources(world["lore"]):
        context_builder.register(contributor)

    llm_provider = make_provider(args.provider)

    # 角色内容与行为策略都在 JSON 里；这里只把内容装配成运行时档案
    channels = channel_plan_from_cards(cards, configs)

    record_store = JsonRecordStore(Path(args.saves) / "records.jsonl")
    # 静态拓扑由 runtime 持有；这里只登记纯通道边与权限配置
    # 工具网关用可注册表：内置只读工具 + 插件注册的工具都进这里
    tool_registry = ToolRegistry()

    async def _look(call, role_id: str) -> ToolResult:
        """只读工具：返回该角色可见视图。"""
        return ToolResult(
            call.call_id,
            True,
            {
                "view": game.get_role_view(role_id).data,
                "note": "这是游戏提供的观察结果，不是世界全量状态",
            },
        )

    async def _get_time(call, role_id: str) -> ToolResult:
        """只读工具：返回世界时间。"""
        state = game.get_world_state()
        return ToolResult(
            call.call_id,
            True,
            {"time_of_day": state.get("time_of_day"), "day": state.get("day")},
        )

    tool_registry.register("look", _look)
    tool_registry.register("get_time", _get_time)

    session = build_game_session(
        adapter=TextGameAdapter(game),
        input_adapter=BroadcastAdapter(
            group_resolver({"village": role_names})
        ),
        llm_provider=llm_provider,
        context_builder=context_builder,
        record_store=record_store,
        tool_registry=tool_registry,
        edge_permissions=True,
        channel_permissions=channels.permissions,
    )
    await apply_channel_plan(session, channels)
    events = session.events
    events.on_event(ActivationDecided, on_admitted)
    events.on_event(InboundEventDropped, on_dropped)
    events.on_event(ToolCompleted, on_tool)

    # 默认栈由 build_game_session 安装；游戏侧只提供适配器与内容装配。

    for card in cards:
        await session.open_role(
            card, configs=configs.get(card.id) or {}
        )  # 建节点 + 从存档恢复历史

    plugin_loader = PluginLoader(
        api_factory=session.make_api,
        role_api_factory=session.make_role_hooks_api,
        interface_api_factory=session.interface_api,
    )
    plugin_config = {"groups": {"village": role_names}}
    if args.plugin and not plugin_loader.load_file(
        args.plugin, config=plugin_config
    ):
        raise SystemExit(f"插件加载失败: {args.plugin}")
    if args.plugins_dir:
        count = plugin_loader.load_directory(
            args.plugins_dir, config=plugin_config
        )
        print(f"插件目录已加载 {count} 个: {args.plugins_dir}")
    if plugin_loader.loaded_count:
        print(f"已加载插件: {plugin_loader.loaded_count} 个")

    start_role_id = args.role if args.role in role_names else cards[0].id
    print("=== 石炉村 demo（MockProvider 为离线替身，输出不代表真实 LLM）===")
    print("试试 /notice 0.9 广场上有人大喊：有贼！ 看哪些 NPC 会主动反应。")
    print(f"记录文件: {Path(args.saves) / 'records.jsonl'}")
    await session.start()
    try:
        await repl(session, game, cards, start_role_id)
    finally:
        plugin_loader.close()
        await session.stop()
    print("再见。历史已保存到", args.saves)


if __name__ == "__main__":
    asyncio.run(main())
