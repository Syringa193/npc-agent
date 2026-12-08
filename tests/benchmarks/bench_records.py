"""角色记录与检查点的 10k 轮基准。

运行方式：
    python -m tests.benchmarks.bench_records
    python -m tests.benchmarks.bench_records --rounds 10000 --backend sqlite

脚本只使用公开的 RoleStore 与记录存储实现，不写入仓库目录；输出 JSON
供人工比较 append、checkpoint 与重新打开的成本。
"""

from __future__ import annotations

import argparse
import json
import statistics
import tempfile
import time
from pathlib import Path

from conversation.role.store.record_store import (
    JsonRecordStore,
    SqliteRecordStore,
)
from conversation.role.store.role_store import RoleStore
from conversation.role.types import HistoryEntry, RoleCard


def _percentile(values: list[float], ratio: float) -> float:
    """返回已排序样本的指定分位数。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(len(ordered) * ratio))
    return ordered[index]


def run_benchmark(
    rounds: int, checkpoint_interval: int, backend: str = "json"
) -> dict:
    """跑一轮追加/检查点/重开基准并返回指标。"""
    card = RoleCard("bench", "基准角色", "基准设定")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        if backend == "sqlite":
            records = SqliteRecordStore(root / "records.sqlite3")
            record_path = root / "records.sqlite3"
        else:
            records = JsonRecordStore(root / "records.jsonl")
            record_path = root / "records.jsonl"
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
        checkpoint_frames = sum(
            len(path.read_text(encoding="utf-8").splitlines())
            for path in checkpoints.glob("*.ckpt.jsonl")
        )

        reopened_records = (
            SqliteRecordStore(record_path)
            if backend == "sqlite"
            else JsonRecordStore(record_path)
        )
        reopened = RoleStore(
            reopened_records,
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
            for path in checkpoints.glob("*.ckpt.jsonl")
        )
        _close(records)
        _close(reopened_records)
        return {
            "backend": backend,
            "rounds": rounds,
            "checkpoint_interval": checkpoint_interval,
            "record_bytes": record_path.stat().st_size,
            "sidecar_bytes": sidecar_bytes,
            "checkpoint_frames": checkpoint_frames,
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


def _close(store: object) -> None:
    """关闭可选存储连接。"""
    close = getattr(store, "close", None)
    if callable(close):
        close()


def main() -> None:
    """解析参数并打印基准结果。"""
    parser = argparse.ArgumentParser()
    parser.add_argument("--rounds", type=int, default=10000)
    parser.add_argument("--checkpoint-interval", type=int, default=200)
    parser.add_argument(
        "--backend", choices=("json", "sqlite", "both"), default="both"
    )
    args = parser.parse_args()
    backends = (
        ("json", "sqlite") if args.backend == "both" else (args.backend,)
    )
    result = {
        backend: run_benchmark(
            max(1, args.rounds),
            max(1, args.checkpoint_interval),
            backend,
        )
        for backend in backends
    }
    print(
        json.dumps(
            result[backends[0]]
            if len(backends) == 1
            else result,
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
