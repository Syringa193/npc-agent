"""把角色记录流增量同步成角色私有记忆投影。"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from conversation.role.types import HistoryEntry

from .records import MemoryRecord
from .store import MemoryStore


def event_id(event: dict[str, Any]) -> str:
    """返回事件稳定 id；缺失时使用内容哈希。"""
    raw = event.get("id")
    if raw:
        return str(raw)
    digest = hashlib.sha1(
        json.dumps(event, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:12]
    return f"event:{digest}"


def history_record(
    role_id: str, seq: int, entry: HistoryEntry, view: dict
) -> MemoryRecord:
    """把一条投影历史转成可检索记忆记录。"""
    content = entry.text
    if not content:
        content = json.dumps(
            entry.payload, ensure_ascii=False, sort_keys=True, default=str
        )
    if entry.lane == "assistant" and entry.source_id in {None, role_id}:
        text = f"你：{content}"
        kind = "dialogue"
    elif entry.lane in {"assistant", "user"}:
        if entry.source_id in {None, "player"}:
            speaker = "玩家"
        else:
            speaker = entry.source_id
        text = f"{speaker}：{content}"
        kind = "dialogue"
    else:
        text = f"你感知到：{content}"
        kind = "perception"
    raw = json.dumps(
        [
            seq,
            entry.kind,
            entry.lane,
            entry.relation,
            entry.source_id,
            entry.text,
        ],
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]
    return MemoryRecord(
        id=f"{role_id}:history:{digest}",
        role_id=role_id,
        kind=kind,
        text=text,
        game_time=str(view.get("time", "")),
        source="witnessed",
        importance=2,
        entities=tuple(view.get("present_roles") or ()),
        location=str(view.get("location", "")),
        audience=tuple(view.get("present_roles") or ()),
        time_index=float(view.get("time_index", 0.0)),
        decay_per_day=0.35,
    )


def event_record(role_id: str, event: dict, view: dict) -> MemoryRecord:
    """把游戏事件转成记忆记录。"""
    return MemoryRecord(
        id=f"{role_id}:{event_id(event)}",
        role_id=role_id,
        kind=str(event.get("kind", "perception")),
        text=str(event.get("text", "")),
        game_time=str(event.get("time", view.get("time", ""))),
        source=str(event.get("source", "witnessed")),
        confidence=float(event.get("confidence", 1.0)),
        importance=int(event.get("importance", 3)),
        entities=tuple(event.get("entities") or ()),
        location=str(event.get("location", view.get("location", ""))),
        audience=tuple(event.get("audience") or ()),
        secret=bool(event.get("secret", False)),
        tags=tuple(event.get("tags") or ()),
        valence=float(event.get("valence", 0.0)),
        time_index=float(event.get("time_index", view.get("time_index", 0.0))),
        decay_per_day=float(event.get("decay_per_day", 0.0)),
        pinned=bool(event.get("pinned", False)),
    )


def summary_record(role_id: str, summary: dict, view: dict) -> MemoryRecord:
    """把游戏侧摘要转成 pinned 记忆记录。"""
    text = str(summary.get("text") or summary.get("summary") or "")
    raw_id = summary.get("id") or text
    return MemoryRecord(
        id=f"{role_id}:summary:{raw_id}",
        role_id=role_id,
        kind="summary",
        text=text,
        game_time=str(summary.get("time", view.get("time", ""))),
        source="summary",
        importance=int(summary.get("importance", 5)),
        time_index=float(summary.get("time_index", view.get("time_index", 0.0))),
        pinned=bool(summary.get("pinned", True)),
        audience=tuple(summary.get("audience") or ()),
    )


def sync_store(
    store: MemoryStore,
    role_id: str,
    history: list[HistoryEntry],
    view: dict[str, Any],
) -> None:
    """增量同步历史，并按稳定 id 去重游戏事件与摘要。"""
    seen = store.history_seen(role_id)
    for entry in history:
        if entry.seq <= seen:
            continue
        store.add(history_record(role_id, entry.seq, entry, view))
        seen = max(seen, entry.seq)
    store.set_history_seen(role_id, seen)

    for event in view.get("events") or ():
        if isinstance(event, dict):
            store.add(event_record(role_id, event, view))
    summaries = view.get("summaries") or ()
    if isinstance(summaries, dict):
        summaries = [summaries]
    for summary in summaries:
        if isinstance(summary, dict) and (
            summary.get("text") or summary.get("summary")
        ):
            store.add(summary_record(role_id, summary, view))


__all__ = ["event_id", "event_record", "history_record", "summary_record", "sync_store"]
