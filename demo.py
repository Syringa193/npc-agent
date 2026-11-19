"""最小可执行 demo：石炉村，两个角色，控制台模拟游戏引擎。

用法（在项目根目录）：
    python demo.py                                    # MockProvider，无需 key
    python demo.py --extension extensions/example_hooks.py   # 挂上示例扩展
    python demo.py --provider openai                  # 真实模型，环境变量配置：
        NPC_LLM_BASE_URL / NPC_LLM_API_KEY / NPC_LLM_MODEL
        云端示例：base_url=https://api.deepseek.com/v1  model=deepseek-chat
        本地示例：base_url=http://localhost:11434/v1  api_key=ollama  model=qwen3:4b

命令：
    /talk <role_id>   切换对话对象（blacksmith / elder）
    /wave            向"村庄"组广播挥手 —— 组路由 + 并行响应演示
    /notice <0-1> <事件>  向"村庄"组广播环境事件，由 graph 准入 + activation 粗筛
    /mode <role> off|auto|forced  游戏侧修改角色启动授权
    /state           打印当前世界状态
    /runtime         打印图（节点 + 边）与调度状态
    /graph           打印影响图（谁能改谁、作用域、是否知情）
    /lane <role> <lane>  把角色放进共享 lane（同 lane 串行）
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

from npc_agent.content import load_role_cards, load_world
from npc_agent.conversation.role.context.builder import ContextBuilder
from npc_agent.conversation.role.context.contributors import default_contributors
from npc_agent.conversation.graph import GraphTopology
from npc_agent.conversation.role.provider.base import LLMProvider
from npc_agent.conversation.role.provider.mock import MockProvider
from npc_agent.conversation.role import RoleCard, RoleProfile
from npc_agent.conversation.role.store import JsonRoleStore
from npc_agent.inbound import (
    BroadcastAdapter,
    EngineEvent,
    direct_event,
    group_resolver,
)
from npc_agent.conversation.plugins import ToolRegistry
from npc_agent.conversation.plugins.reference.group_router import GroupRouter
from npc_agent.pipeline.loader import PluginLoader
from npc_agent.conversation.plugins.reference.activation import install_activation_gate
from npc_agent.conversation.plugins.reference.influence import (
    InfluencePlugin,
    edges_from_permissions,
    permissions_from_cards,
)
from npc_agent.observability import JsonlEventLog
from npc_agent.pipeline import Pipeline
from npc_agent.shared.actions import Emote, MoveTo
from npc_agent.shared.start_mode import StartMode
from npc_agent.shared.inputs import (
    EventKind,
    SetStartMode,
)
from npc_agent.shared.tool_contracts import ToolCall, ToolResult
from npc_agent.shared.turn import (
    TurnAdmitted,
    StartModeChanged,
    EventDropped,
    ToolCompleted,
    TurnVetoed,
)
from npc_agent.text_game import TextGame

ROOT = Path(__file__).parent


def make_provider(kind: str) -> LLMProvider:
    if kind == "mock":
        return MockProvider()
    from npc_agent.conversation.role.provider.openai_compat import OpenAICompatProvider

    base_url = os.environ.get("NPC_LLM_BASE_URL")
    api_key = os.environ.get("NPC_LLM_API_KEY")
    model = os.environ.get("NPC_LLM_MODEL")
    if not (base_url and api_key and model):
        raise SystemExit(
            "openai provider 需要环境变量 NPC_LLM_BASE_URL / NPC_LLM_API_KEY / NPC_LLM_MODEL"
        )
    return OpenAICompatProvider(base_url=base_url, api_key=api_key, model=model)


async def repl(
    pipeline: Pipeline,
    game: TextGame,
    cards: list[RoleCard],
    roles,
    router: GroupRouter,
    graph: GraphTopology,
    start_role_id: str,
) -> None:
    current_role_id = start_role_id
    role_names = {card.id: card.name for card in cards}
    print(
        "命令: /talk <role_id> | /wave | /notice <显著度> <事件> | "
        "/mode <role> off|auto|forced | /lane <role> <lane> | "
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
            # 输入层用组路由器展开；各 NPC 有独立队列，gather 并发
            events = router.broadcast(
                "village", lambda role_id: direct_event(role_id, "*玩家向大家挥手*")
            )
            await pipeline.submit_batch(events)  # 同一外部时刻，并行响应
            continue
        if line.startswith("/mode "):
            parts = line.split()
            if len(parts) != 3 or parts[1] not in role_names:
                print("用法: /mode <role> off|auto|forced，role 可选: " + ", ".join(role_names))
                continue
            try:
                mode = StartMode(parts[2].lower())
            except ValueError:
                print("模式必须是 off / auto / forced")
                continue
            await pipeline.submit(SetStartMode(parts[1], mode, "demo"))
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
            # 环境事件：用参考广播适配器把一条引擎事件展开给村庄组；
            # 是否开口由各自的激活策略决定（核心不判断）。
            adapter = BroadcastAdapter(
                group_resolver({"village": router.members("village")})
            )
            notice = EngineEvent(
                kind=EventKind.WORLD_CHANGE,
                source_id="world",
                text=parts[1],
                audience="village",
                salience=salience,
            )
            await pipeline.submit_batch(adapter.adapt(notice))  # 同一外部时刻广播
            continue
        if line == "/state":
            print(json.dumps(game.get_world_state(), ensure_ascii=False, indent=2))
            continue
        if line == "/runtime":
            print(json.dumps(pipeline.snapshot(), ensure_ascii=False, indent=2))
            continue
        if line == "/graph":
            print(json.dumps(graph.snapshot(), ensure_ascii=False, indent=2))
            continue
        if line.startswith("/lane "):
            parts = line.split()
            if len(parts) != 3 or parts[1] not in role_names:
                print("用法: /lane <role> <lane>，role 可选: " + ", ".join(role_names))
                continue
            role = roles.get(parts[1])
            if role is None:
                print("角色不存在")
                continue
            pipeline.runtime.scheduler.set_lane(role.id, parts[2])
            print(f"{role.name} -> lane {parts[2]}（同 lane 内按预约顺序串行）")
            continue
        if line.startswith("/tools "):
            target = line.split(maxsplit=1)[1].strip()
            role = roles.get(target)
            if role is None:
                print("没有这个角色，可选: " + ", ".join(role_names))
                continue
            allowed = role.profile.tools.allowed
            print(
                "工具: 全部开放"
                if allowed is None
                else "工具: " + (", ".join(sorted(allowed)) or "（无）")
            )
            continue
        # 普通对话：串行（同一角色的后句依赖前句）
        await pipeline.submit(direct_event(current_role_id, line))


async def main() -> None:
    parser = argparse.ArgumentParser(description="NPC agent 骨架 demo")
    parser.add_argument("--provider", choices=["mock", "openai"], default="mock")
    parser.add_argument("--content", default=str(ROOT / "content"))
    parser.add_argument("--saves", default=str(ROOT / "saves"))
    parser.add_argument("--role", default=None, help="初始对话对象 id")
    parser.add_argument(
        "--extension",
        default=None,
        help="扩展模块路径（setup(api)；role 插件声明 PLUGIN_KIND='role'）",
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
    if not cards:
        raise SystemExit("content/roles 下没有角色卡")

    game = TextGame({card.id: card.name for card in cards}, world.get("initial_state"))
    role_names = {card.id: card.name for card in cards}
    router = GroupRouter()
    router.add_group("village", role_names)

    async def on_admitted(event: TurnAdmitted) -> None:
        mark = "✓" if event.admitted else "×"
        print(
            f"  [激活 {mark}] "
            f"{role_names.get(event.role_id, event.role_id)}: {event.reason}"
        )

    async def on_dropped(event: EventDropped) -> None:
        print(
            f"  [丢弃] "
            f"{role_names.get(event.role_id, event.role_id)}: {event.reason}"
        )

    async def on_mode_changed(event: StartModeChanged) -> None:
        print(
            f"  [模式] "
            f"{role_names.get(event.role_id, event.role_id)} -> {event.mode}"
        )

    async def on_vetoed(event: TurnVetoed) -> None:
        print(
            f"  [精筛否决] "
            f"{role_names.get(event.role_id, event.role_id)}: {event.text[:40]}"
        )

    async def on_tool(event: ToolCompleted) -> None:
        mark = "✓" if event.result.ok else "×"
        print(
            f"  [工具 {mark}] "
            f"{role_names.get(event.role_id, event.role_id)}: {event.call.name}"
        )

    context_builder = ContextBuilder()
    for contributor in default_contributors(world["lore"]):
        context_builder.register(contributor)

    llm_provider = make_provider(args.provider)

    # 角色内容与行为策略都在 JSON 里；这里只把内容装配成运行时档案
    profiles = [RoleProfile.from_card(card) for card in cards]
    permissions = permissions_from_cards(cards)
    edges = edges_from_permissions(permissions)

    role_store = JsonRoleStore(Path(args.saves))
    # 静态拓扑只保留角色成员与纯通道边；权限/激活/内部效果由插件解释
    graph = GraphTopology(edges=edges)
    # 工具网关用可注册表：内置只读工具 + 插件注册的工具都进这里
    tool_registry = ToolRegistry()

    async def _look(call, role_id: str) -> ToolResult:
        return ToolResult(
            call.call_id,
            True,
            {
                "view": game.get_role_view(role_id),
                "note": "这是游戏提供的观察结果，不是世界全量状态",
            },
        )

    async def _get_time(call, role_id: str) -> ToolResult:
        state = game.get_world_state()
        return ToolResult(
            call.call_id,
            True,
            {"time_of_day": state.get("time_of_day"), "day": state.get("day")},
        )

    tool_registry.register("look", _look)
    tool_registry.register("get_time", _get_time)

    pipeline = Pipeline(
        llm_provider=llm_provider,
        context_builder=context_builder,
        role_store=role_store,
        game_input=game,
        game_output=game,
        topology=graph,
        tool_registry=tool_registry,
        tool_gateway=tool_registry,
    )
    roles = pipeline.runtime.roles
    events = pipeline.events
    events.on_event(TurnAdmitted, on_admitted)
    events.on_event(EventDropped, on_dropped)
    events.on_event(StartModeChanged, on_mode_changed)
    events.on_event(TurnVetoed, on_vetoed)
    events.on_event(ToolCompleted, on_tool)

    # 从第一天记录：上下文块 hash/字数、usage、阶段耗时、动作与降级
    event_log_path = Path(args.saves) / "events.jsonl"
    JsonlEventLog(event_log_path).attach(events)

    # demo 的输入策略：环境事件按角色卡里的 activation 参数粗筛（参考插件）。
    # 核心不做判断；游戏/输入层可以替换这个闸门。核心动作注册表默认空，
    # 参考动作 emote/move_to 由装配方注册。
    demo_api = pipeline.make_api()
    demo_api.register_action("emote", Emote)
    demo_api.register_action("move_to", MoveTo)
    install_activation_gate(demo_api)

    for profile in profiles:
        await pipeline.open_role(profile)  # 建节点 + 从存档恢复历史
    influence = InfluencePlugin(
        roles=roles,
        events=pipeline.events,
        runtime=pipeline.runtime,
        permissions=permissions,
    )
    influence.install(demo_api)

    plugin_loader = PluginLoader(
        api_factory=pipeline.make_api,
        role_api_factory=pipeline.make_role_hooks_api,
        interface_api_factory=pipeline.interface_api,
    )
    if args.extension and not plugin_loader.load_file(args.extension):
        raise SystemExit(f"扩展加载失败: {args.extension}")
    if args.plugins_dir:
        count = plugin_loader.load_directory(args.plugins_dir)
        print(f"插件目录已加载 {count} 个: {args.plugins_dir}")
    if plugin_loader.loaded_count:
        print(f"已加载插件: {plugin_loader.loaded_count} 个")

    start_role_id = args.role if args.role in role_names else cards[0].id
    print("=== 石炉村 demo（MockProvider 为离线替身，输出不代表真实 LLM）===")
    print("试试 /notice 0.9 广场上有人大喊：有贼！ 看哪些 NPC 会主动反应。")
    print(f"事件日志: {event_log_path}")
    await repl(pipeline, game, cards, roles, router, graph, start_role_id)
    plugin_loader.close()
    print("再见。历史已保存到", args.saves)


if __name__ == "__main__":
    asyncio.run(main())
