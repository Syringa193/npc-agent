"""运行全部开发者场景：python -m scenarios.run_all"""

import asyncio
import json
import sys
import traceback

from . import dialogue, director, memory, proactive, village, wavefront

SCENARIOS = [
    ("单角色对话 / 工具 / 存档", dialogue.run),
    ("村庄广播 / 传播 / lane", village.run),
    ("A/B 多轮对话（波前自动传播）", director.run),
    ("波前图 G/H/I/J/K（扇入 / 时间轴 / 死锁 / 配额 / 改图对账）", wavefront.run),
    ("上下文扩展 E/F（历史窗口 / contributor 注入知识）", memory.run),
    ("主动发起（角色卡目标 / 人格自检闸门）", proactive.run),
]


async def main() -> int:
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
