"""运行全部开发者场景：python -m tests.scenarios.run_all"""

import asyncio
import json
import sys
import traceback

from . import (
    capabilities,
    director,
    greyhaven,
    greyhaven_beacon_testimony,
    greyhaven_chain,
    greyhaven_save,
    memory,
    meeting,
    meeting_lab,
    proactive,
    causal_propagation,
    village,
)

SCENARIOS = [
    ("村庄广播 / 传播 / 并行", village.run),
    ("A/B 多轮对话（因果传播驱动）", director.run),
    ("因果传播（延迟合并 / 改图对账 / 深度预算）", causal_propagation.run),
    ("上下文扩展 E/F（历史窗口 / contributor 注入知识）", memory.run),
    ("多角色会议（结构化 act / 私有可见性 / 因果顺序）", meeting.run),
    ("会议实验（双会并行 / 外界剪边 / 私有投影 / 会话隔离）", meeting_lab.run),
    ("主动发起（角色卡目标 / 人格自检闸门）", proactive.run),
    ("灰港第 1 幕（测试记忆 / 秘密门控 / 离屏信息）", greyhaven.run),
    ("灰港短故事《黎明前的证词》（会议 / 私有证词 / 外界剪边 / 黎明公议）", greyhaven_beacon_testimony.run),
    ("灰港五幕游戏导演（主路径 + 关键分支）", greyhaven_chain.run),
    ("灰港组合存档（游戏状态 + 历史 + 测试 MemoryStore）", greyhaven_save.run),
    ("能力面（技能按需正文 / proposal 最终提交）", capabilities.run),
]


async def main() -> int:
    """逐个运行场景并汇总通过数。"""
    if not __debug__:
        print(
            "场景验收依赖 assert，不能用 python -O 运行",
            file=sys.stderr,
        )
        return 1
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
