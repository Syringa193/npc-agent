"""角色记录与侧车检查点的 10k 轮基准。

运行方式：
    python -m tests.benchmarks.bench_records
    python -m tests.benchmarks.bench_records --rounds 10000 --checkpoint-interval 200

脚本只使用公开的 RoleStore 与 JsonRecordStore，不写入仓库目录；输出 JSON
供人工比较 append、checkpoint 与重新打开的成本。
"""

from __future__ import annotations

import argparse
import json
import statistics
import tempfile
import time
from pathlib import Path

from conversation.role.store.record_store import JsonRecordStore
from conversation.role.store.role_store import RoleStore
from conversation.role.types import HistoryEntry, RoleCard


def _percentile(values: list[float], ratio: float) -> float:
    """返回已排序样本的指定分位数。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(len(ordered) * ratio))
    return ordered[index]


def run_benchmark(rounds: int, checkpoint_interval: int) -> dict:
    """跑一轮追加/检查点/重开基准并返回指标。"""
    card = RoleCard("bench", "基准角色", "基准设定")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        records = JsonRecordStore(root / "records.jsonl")
        checkpoints = root / "role-checkpoints"
        store = RoleStore(
            records,
            checkpoint_interval=checkpoint_interval,
            checkpoint_dir=checkpoints,
        )
        state = store.load("bench", card, {})
        history = list(state.history)
        append_times: list[float] = []
        checkpoint_times: list[float] = []
        checkpoint_writes = 0
        last_seq = state.last_seq
        for index in range(rounds):
            entry = HistoryEntry(
                "observation", {"text": f"row-{index}"}
            )
            started = time.perf_counter()
            committed = store.save(
                "bench",
                card=card,
                configs={},
                updates=(),
                history=(entry,),
            )
            append_times.append(
                (time.perf_counter() - started) * 1000
            )
            history.extend(committed)
            if committed:
                last_seq = committed[-1].seq
            if store.checkpoint_due("bench"):
                started = time.perf_counter()
                if store.checkpoint_if_due(
                    "bench",
                    card=card,
                    configs={},
                    history=tuple(history),
                    last_seq=last_seq,
                ):
                    checkpoint_times.append(
                        (time.perf_counter() - started) * 1000
                    )
                    checkpoint_writes += 1
        started = time.perf_counter()
        store.checkpoint(
            "bench",
            card=card,
            configs={},
            history=tuple(history),
            last_seq=last_seq,
        )
        final_checkpoint_ms = (time.perf_counter() - started) * 1000

        reopened = RoleStore(
            records,
            checkpoint_interval=checkpoint_interval,
            checkpoint_dir=checkpoints,
        )
        started = time.perf_counter()
        loaded = reopened.load(
            "bench", card, {}, ensure_open=False
        )
        open_ms = (time.perf_counter() - started) * 1000
        sidecar_bytes = sum(
            path.stat().st_size
            for path in checkpoints.glob("*.ckpt.json")
        )
        return {
            "rounds": rounds,
            "checkpoint_interval": checkpoint_interval,
            "record_bytes": (root / "records.jsonl").stat().st_size,
            "sidecar_bytes": sidecar_bytes,
            "append_p50_ms": statistics.median(append_times),
            "append_p95_ms": _percentile(append_times, 0.95),
            "checkpoint_writes": checkpoint_writes,
            "checkpoint_total_ms": sum(checkpoint_times),
            "checkpoint_max_ms": max(checkpoint_times, default=0.0),
            "final_checkpoint_ms": final_checkpoint_ms,
            "reopen_ms": open_ms,
            "replay_history": len(loaded.history),
            "append_history": len(history),
        }


def main() -> None:
    """解析参数并打印基准结果。"""
    parser = argparse.ArgumentParser()
    parser.add_argument("--rounds", type=int, default=10000)
    parser.add_argument("--checkpoint-interval", type=int, default=200)
    args = parser.parse_args()
    print(
        json.dumps(
            run_benchmark(
                max(1, args.rounds), max(1, args.checkpoint_interval)
            ),
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
