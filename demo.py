"""最小可执行 demo：石炉村，两个 NPC，控制台模拟游戏引擎。

用法（在项目根目录）：
    python demo.py                                    # MockProvider，无需 key
    python demo.py --extension extensions/example_hooks.py   # 挂上示例扩展
    python demo.py --provider openai                  # 真实模型，环境变量配置：
        NPC_LLM_BASE_URL / NPC_LLM_API_KEY / NPC_LLM_MODEL
        云端示例：base_url=https://api.deepseek.com/v1  model=deepseek-chat
        本地示例：base_url=http://localhost:11434/v1  api_key=ollama  model=qwen3:4b

命令：
    /talk <npc_id>   切换对话对象（blacksmith / elder）
    /wave            向所有 NPC 挥手 —— 并行响应演示（asyncio.gather）
    /state           打印当前世界状态
    /quit            退出（普通对话是串行的，符合"后句依赖前句"）
"""

import argparse
import asyncio
import importlib.util
import json
import logging
import os
import sys
from pathlib import Path

from npc_agent.content import load_characters, load_world
from npc_agent.conversation.context.builder import ContextBuilder
from npc_agent.conversation.context.contributors import default_contributors
from npc_agent.conversation.provider.mock import MockProvider
from npc_agent.conversation.session.manager import SessionManager
from npc_agent.conversation.session.store import JsonSessionStore
from npc_agent.game import TextGame
from npc_agent.outbound.dispatcher import ActionDispatcher
from npc_agent.pipeline import NpcPipeline
from npc_agent.shared.events import PlayerSpoke
from npc_agent.shared.hooks import HookBus

ROOT = Path(__file__).parent


def load_extension(path: str, hooks: HookBus) -> None:
    """扩展加载约定：模块暴露 setup(hooks)。完整加载器将来在此基础上扩展。"""
    path = Path(path)
    spec = importlib.util.spec_from_file_location(f"ext_{path.stem}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.setup(hooks)


def make_provider(kind: str):
    if kind == "mock":
        return MockProvider()
    from npc_agent.conversation.provider.openai_compat import OpenAICompatProvider

    base_url = os.environ.get("NPC_LLM_BASE_URL")
    api_key = os.environ.get("NPC_LLM_API_KEY")
    model = os.environ.get("NPC_LLM_MODEL")
    if not (base_url and api_key and model):
        raise SystemExit(
            "openai provider 需要环境变量 NPC_LLM_BASE_URL / NPC_LLM_API_KEY / NPC_LLM_MODEL"
        )
    return OpenAICompatProvider(base_url=base_url, api_key=api_key, model=model)


async def repl(pipeline: NpcPipeline, game: TextGame, characters, start_npc: str) -> None:
    current = start_npc
    names = {c.id: c.name for c in characters}
    print("命令: /talk <npc_id> | /wave(并行) | /state | /quit")
    print(f"当前对话对象: {names[current]} ({current})\n")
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
            if target in names:
                current = target
                print(f"已切换对话对象: {names[current]}")
            else:
                print(f"没有这个 NPC，可选: {', '.join(names)}")
            continue
        if line == "/wave":
            # 并行演示：各 NPC 互不影响，gather 并发；每个 NPC 内部仍有自己的锁
            events = [PlayerSpoke(c.id, "*玩家向大家挥手*") for c in characters]
            await asyncio.gather(*(pipeline.handle(e) for e in events))
            continue
        if line == "/state":
            print(json.dumps(game.get_state(), ensure_ascii=False, indent=2))
            continue
        # 普通对话：串行（同一 NPC 的后句依赖前句）
        await pipeline.handle(PlayerSpoke(current, line))


async def main() -> None:
    parser = argparse.ArgumentParser(description="NPC agent 骨架 demo")
    parser.add_argument("--provider", choices=["mock", "openai"], default="mock")
    parser.add_argument("--content", default=str(ROOT / "content"))
    parser.add_argument("--saves", default=str(ROOT / "saves"))
    parser.add_argument("--npc", default=None, help="初始对话对象 id")
    parser.add_argument("--extension", default=None, help="扩展模块路径（暴露 setup(hooks)）")
    parser.add_argument("--quiet", action="store_true", help="隐藏上下文观测日志")
    args = parser.parse_args()

    for stream in (sys.stdout, sys.stderr):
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
    characters = load_characters(Path(args.content))
    if not characters:
        raise SystemExit("content/characters 下没有角色卡")

    game = TextGame({c.id: c.name for c in characters}, world.get("initial_state"))
    hooks = HookBus()
    builder = ContextBuilder()
    for contributor in default_contributors(world["lore"]):
        builder.register(contributor)
    sessions = SessionManager(JsonSessionStore(Path(args.saves)))
    for character in characters:
        sessions.open(character)  # 自动从存档恢复历史
    dispatcher = ActionDispatcher(game, hooks)
    pipeline = NpcPipeline(make_provider(args.provider), builder, sessions, dispatcher, hooks, game)

    if args.extension:
        load_extension(args.extension, hooks)
        print(f"已加载扩展: {args.extension}")

    start_npc = args.npc if args.npc in {c.id for c in characters} else characters[0].id
    print("=== 石炉村 demo（MockProvider 为离线替身，输出不代表真实 LLM）===")
    await repl(pipeline, game, characters, start_npc)
    print("再见。历史已保存到", args.saves)


if __name__ == "__main__":
    asyncio.run(main())