"""角色记忆的确定性检索与摘要，不调用 LLM。

检索按重要度、新近度、实体重合与置信度排序；摘要排除秘密，并把候选 audience
取交集，交集为空时放弃摘要，避免摘要扩大信息可见范围。
"""

from __future__ import annotations

import copy

from .records import MemoryRecord
from .store import MemoryStore


def query_text(trigger_text: str) -> str:
    """把本回合触发文本作为检索查询。"""
    return trigger_text or ""


def score_record(
    record: MemoryRecord,
    index: int,
    total: int,
    query: str,
    query_entities: set[str],
    goal_text: str,
    current_time_index: float,
) -> float:
    """按重要性、新近度、实体重合与置信度计算检索分数。"""
    recency = index / max(1, total - 1)
    terms = tuple(str(term) for term in record.entities + record.tags)
    overlap = sum(
        1
        for term in terms
        if term in query_entities or (term and term in query)
    )
    if record.location and record.location in query_entities:
        overlap += 1
    if goal_text:
        overlap += sum(1 for term in terms if term and term in goal_text)
    importance = record.effective_importance(current_time_index)
    return importance * 2 + recency * 2 + overlap * 3 + record.confidence


def summarize_records(
    store: MemoryStore,
    role_id: str,
    *,
    summary_id: str,
    game_time: str = "",
    time_index: float = 0.0,
    limit: int = 8,
    max_chars: int = 600,
) -> MemoryRecord | None:
    """把近期重要事件与承诺确定性压成一条 pinned 摘要，不调用 LLM。

    秘密和旧摘要不参与候选；只取重要事件/承诺，并将 audience 求交集，交集为空
    时放弃摘要。结果写回 store，避免摘要扩大原记录的可见范围。
    """
    if limit <= 0 or max_chars <= 0:
        return None
    records = [
        record
        for record in store.for_role(role_id)
        if not record.secret
        and record.kind != "summary"
        and (record.importance >= 4 or record.kind in ("promise", "evidence"))
    ]
    if not records:
        return None
    audiences = [set(record.audience) for record in records if record.audience]
    if audiences:
        audience = set.intersection(*audiences)
        if not audience:
            return None
    else:
        audience = set()
    records.sort(key=lambda record: (record.time_index, record.importance))
    lines = []
    for record in reversed(records[-limit:]):
        when = f"{record.game_time}：" if record.game_time else ""
        lines.append(f"{when}{record.text}")
    summary = MemoryRecord(
        id=f"{role_id}:summary:{summary_id}",
        role_id=role_id,
        kind="summary",
        text="；".join(lines)[:max_chars],
        game_time=game_time,
        source="summary",
        importance=5,
        time_index=time_index,
        pinned=True,
        audience=tuple(sorted(audience)),
    )
    store.add(summary)
    return copy.deepcopy(summary)


__all__ = ["query_text", "score_record", "summarize_records"]
