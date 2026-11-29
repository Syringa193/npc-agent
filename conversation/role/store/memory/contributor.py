"""记忆来源：检索注入与秘密门控。

渲染前同步尚未处理的历史和事件，再按信任、证据、承诺决定秘密是否透露。
普通记忆排除 secret，并按有效重要度、新近度、实体重合、置信度和 audience
排序；摘要由 retrieval 生成，contributor 只负责检索结果与秘密的上下文渲染，
角色状态渲染由 context.state 负责。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from conversation.role.protocols import ContextContributor, ContextRolePort
from conversation.role.types import GameView, Message, StabilityTier

from .records import MemoryRecord, SecretRecord
from .retrieval import query_text, score_record
from .store import MemoryStore
from .sync import sync_store


def _trigger_text(payload: dict[str, Any]) -> str:
    """优先渲染默认 text/goal 字段，其余开放字段序列化为 JSON。"""
    for key in ("text", "goal"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)

_SOURCE_LABELS = {
    "witnessed": "亲眼",
    "heard": "听说",
    "rumor": "谣言",
    "read": "读到",
    "inferred": "推断",
    "summary": "摘要",
}


def _trust(view: dict[str, Any], target: str) -> float:
    """读取角色对某目标的信任值；缺失按 0 处理。"""
    relationships = view.get("relationships") or {}
    values = relationships.get(target) if isinstance(relationships, dict) else None
    if isinstance(values, dict):
        try:
            return float(values.get("trust", 0.0))
        except (TypeError, ValueError):
            return 0.0
    return 0.0


class MemoryContributor(ContextContributor):
    """把长期记忆与秘密门控结果渲染成稳定的系统上下文。"""

    source = "long_term_memory"
    tier = StabilityTier.SLOW

    def __init__(
        self,
        store: MemoryStore,
        *,
        max_records: int = 6,
        max_chars: int = 1200,
        include_dialogue: bool = False,
        view_provider: Callable[[str], dict[str, Any]] | None = None,
    ) -> None:
        """保存记忆存储、检索参数与显式渲染上下文来源。"""
        self._store = store
        self._max_records = max_records
        self._max_chars = max_chars
        self._include_dialogue = include_dialogue
        self._view_provider = view_provider or (lambda role_id: {})
        self.last_selected: dict[str, tuple[MemoryRecord, ...]] = {}

    def render(
        self,
        role: ContextRolePort,
        trigger: dict[str, Any],
        game_view: GameView | None,
    ) -> list[Message]:
        """同步新记忆后渲染秘密与检索结果。"""
        view = self._view_provider(role.id)
        sync_store(self._store, role.id, list(role.history_snapshot()), view)
        lines: list[str] = []
        self._render_secrets(role.id, view, lines)
        self._render_memories(role, _trigger_text(trigger), view, lines)
        if not lines:
            return []
        return [Message("system", "\n".join(lines)[: self._max_chars])]

    def _render_secrets(
        self, role_id: str, view: dict, lines: list[str]
    ) -> None:
        """渲染可透露与需要隐瞒的秘密。"""
        secrets = [
            SecretRecord.from_dict(role_id, item)
            for item in (view.get("secrets") or ())
            if isinstance(item, dict)
        ]
        if not secrets:
            return
        trust = _trust(view, "player")
        evidence = set(view.get("evidence") or ())
        promises = view.get("promises") or ()
        revealed = [
            s for s in secrets if s.can_reveal(trust, evidence, promises)
        ]
        hidden = [s for s in secrets if s not in revealed]

        if revealed:
            lines.append("[你知道的秘密]")
            lines.extend(f"- {secret.text}" for secret in revealed)
        if hidden:
            lines.append("[你隐瞒的事]")
            for secret in hidden:
                if secret.public_version:
                    lines.append(f"- 对外说法：{secret.public_version}")
                else:
                    lines.append("- 你暂时不会主动提起这件事。")

    def _render_memories(
        self,
        role: ContextRolePort,
        trigger_source: str,
        view: dict,
        lines: list[str],
    ) -> None:
        """检索并渲染当前角色可见的长期记忆，同时记录本次选择供观测。

        先排除秘密、已衰减记录和 audience 不相交记录，再按查询/实体/目标打分；
        last_selected 只是观测快照，不参与记忆权威状态或后续去重。
        """
        self.last_selected[role.id] = ()
        current_index = float(view.get("time_index", 0.0))
        present = set(view.get("present_roles") or ())
        records = [
            record
            for record in self._store.for_role(role.id)
            if not record.secret
            and record.effective_importance(current_index) > 0
            and (self._include_dialogue or record.kind != "dialogue")
        ]
        records = [
            record
            for record in records
            if not record.audience
            or (present and present.intersection(record.audience))
        ]
        if not records:
            return

        query = query_text(trigger_source)
        query_entities = set(present)
        if view.get("location"):
            query_entities.add(str(view["location"]))
        goals = " ".join(
            str(goal.get("text", "")) if isinstance(goal, dict) else str(goal)
            for goal in (view.get("goals") or ())
        )
        ranked = sorted(
            enumerate(records),
            key=lambda item: score_record(
                item[1],
                item[0],
                len(records),
                query,
                query_entities,
                goals,
                current_index,
            ),
            reverse=True,
        )
        selected = [record for _, record in ranked[: self._max_records]]
        self.last_selected[role.id] = tuple(selected)
        if not selected:
            return
        lines.append("[你记得]")
        for record in selected:
            source = _SOURCE_LABELS.get(record.source, record.source)
            when = f"，{record.game_time}" if record.game_time else ""
            lines.append(f"- （{source}{when}）{record.text}")


__all__ = ["MemoryContributor"]
