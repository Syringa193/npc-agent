"""把角色历史与游戏视图增量同步成记忆记录。"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from conversation.types import HistoryEntry

from .memory_records import MemoryRecord
from .memory_store import MemoryStore


def memory_view(game_view: dict[str, Any] | None) -> dict[str, Any]:
    """取出游戏视图里的私有记忆槽；非字典视为空。"""
    data = (game_view or {}).get("_memory")
    return data if isinstance(data, dict) else {}


def event_id(event: dict[str, Any]) -> str:
    """返回事件稳定 id；缺失时用内容哈希生成。"""
    raw = event.get("id")
    if raw:
        return str(raw)
    digest = hashlib.sha1(
        json.dumps(event, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:12]
    return f"event:{digest}"


def history_record(
    role_id: str, index: int, entry: HistoryEntry, view: dict
) -> MemoryRecord:
    """把一条中立历史条目转成记忆记录。"""
    content = entry.payload.get("text") or entry.payload.get("say")
    if content is None:
        content = json.dumps(
            entry.payload, ensure_ascii=False, sort_keys=True, default=str
        )
    if entry.kind == "observation":
        text = f"你感知到：{content}"
        kind = "perception"
    else:
        speaker = "你" if entry.source_id == role_id else "玩家"
        text = f"{speaker}：{content}"
        kind = "dialogue"
    raw = json.dumps(
        [index, entry.kind, entry.source_id, entry.payload],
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
    """把一条游戏事件转成记忆记录。"""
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
        location=str(event.get("location", "")),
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
    raw_id = summary.get("id")
    if not raw_id:
        raw_id = hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]
    return MemoryRecord(
        id=f"{role_id}:summary:{raw_id}",
        role_id=role_id,
        kind="summary",
        text=text,
        game_time=str(summary.get("time", view.get("time", ""))),
        source="summary",
        importance=int(summary.get("importance", 5)),
        entities=tuple(summary.get("entities") or ()),
        location=str(summary.get("location", view.get("location", ""))),
        audience=tuple(summary.get("audience") or ()),
        tags=tuple(summary.get("tags") or ()),
        time_index=float(
            summary.get("time_index", view.get("time_index", 0.0))
        ),
        decay_per_day=float(summary.get("decay_per_day", 0.05)),
        pinned=bool(summary.get("pinned", True)),
    )


def sync_store(
    store: MemoryStore,
    role_id: str,
    history: list[HistoryEntry],
    view: dict[str, Any],
) -> None:
    """增量同步历史、事件与摘要；已同步部分跳过。"""
    seen = store.history_seen(role_id)
    if seen > len(history):
        seen = len(history)
    for index, entry in enumerate(history[seen:], start=seen):
        store.add(history_record(role_id, index, entry, view))
    store.set_history_seen(role_id, len(history))

    for event in view.get("events") or ():
        if not isinstance(event, dict):
            continue
        identifier = event_id(event)
        if store.event_seen(role_id, identifier):
            continue
        if event.get("role_id") and event["role_id"] != role_id:
            continue
        store.add(event_record(role_id, event, view))
        store.mark_event(role_id, identifier)

    summaries = view.get("summaries") or ()
    if isinstance(summaries, dict):
        summaries = [summaries]
    for summary in summaries:
        if isinstance(summary, dict) and (
            summary.get("text") or summary.get("summary")
        ):
            store.add(summary_record(role_id, summary, view))


__all__ = [
    "event_id",
    "event_record",
    "history_record",
    "memory_view",
    "summary_record",
    "sync_store",
]
