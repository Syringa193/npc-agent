"""运行全部开发者场景：python -m tests.scenarios.run_all"""

import asyncio
import json
import sys
import traceback

from . import (
    dialogue,
    director,
    greyhaven,
    greyhaven_chain,
    greyhaven_save,
    memory,
    proactive,
    causal_propagation,
    village,
)

SCENARIOS = [
    ("单角色对话 / 工具 / 存档", dialogue.run),
    ("村庄广播 / 传播 / 并行", village.run),
    ("A/B 多轮对话（因果传播驱动）", director.run),
    ("因果传播 G/H/I/J/K（扇入 / 时间轴 / 死锁 / 配额 / 改图对账）", causal_propagation.run),
    ("上下文扩展 E/F（历史窗口 / contributor 注入知识）", memory.run),
    ("主动发起（角色卡目标 / 人格自检闸门）", proactive.run),
    ("灰港第 1 幕（记忆 / 秘密门控 / 离屏信息）", greyhaven.run),
    ("灰港五幕游戏导演（主路径 + 关键分支）", greyhaven_chain.run),
    ("灰港组合存档（游戏状态 + 历史 + MemoryStore）", greyhaven_save.run),
]


async def main() -> int:
    """逐个运行场景并汇总通过数。"""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except Exception:
                pass
    failures = 0
    for name, run in SCENARIOS:
        try:
            result = await run()
        except Exception:
            failures += 1
            print(f"[FAIL] {name}")
            traceback.print_exc()
            continue
        print(f"[PASS] {name}")
        print(json.dumps(result, ensure_ascii=False, indent=2))
    print(f"\n{len(SCENARIOS) - failures}/{len(SCENARIOS)} 场景通过")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
