"""记忆来源：检索注入与秘密门控。

渲染前同步尚未处理的历史和事件，再按信任、证据、承诺决定秘密是否透露。
普通记忆排除 secret，并按有效重要度、新近度、实体重合、置信度和 audience
排序；摘要由 retrieval 生成，contributor 只负责检索结果与秘密的上下文渲染，
角色状态渲染由 context.render 负责。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from conversation.role.protocols import (
    ContextContributor,
    ContextRolePort,
)
from conversation.role.context.token_counter import (
    HeuristicTokenCounter,
    truncate_text_to_tokens,
)
from conversation.role.types import (
    Message,
    StabilityTier,
    TrustLevel,
    trigger_text,
)

from .index import LorebookIndex
from .records import SecretRecord
from .retrieval import query_text, score_record
from .store import MemoryStore
from .sync import sync_store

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
    """把长期记忆与秘密门控结果渲染成每轮可变的系统上下文。

    检索与秘密门控依赖当前 trigger 与游戏视图，必须排在历史之后；稳定摘要
    若需要进入前缀缓存，应由独立的 SLOW contributor 提供。
    """

    source = "long_term_memory"
    tier = StabilityTier.VOLATILE
    trust = TrustLevel.UNTRUSTED
    order = 20

    def __init__(
        self,
        store: MemoryStore,
        *,
        max_records: int = 6,
        max_chars: int = 1200,
        max_tokens: int | None = None,
        include_dialogue: bool = False,
        view_provider: Callable[[str], dict[str, Any]] | None = None,
        index: LorebookIndex | None = None,
    ) -> None:
        """保存记忆存储、检索参数、可选 BM25 索引与视图来源。"""
        self._store = store
        self._max_records = max_records
        self._max_chars = max_chars
        self._max_tokens = max_tokens
        self._include_dialogue = include_dialogue
        self._view_provider = view_provider or (lambda role_id: {})
        self._index = index
        self._token_counter = HeuristicTokenCounter()

    def render(
        self,
        role: ContextRolePort,
        trigger: dict[str, Any],
    ) -> list[Message]:
        """同步新记忆后渲染秘密与检索结果。"""
        view = self._view_provider(role.id)
        sync_store(self._store, role.id, list(role.history_snapshot()), view)
        lines: list[str] = []
        self._render_secrets(role.id, view, lines)
        self._render_memories(role, trigger_text(trigger), view, lines)
        if not lines:
            return []
        text = "\n".join(lines)
        if self._max_tokens is not None:
            text = truncate_text_to_tokens(
                text, self._max_tokens, self._token_counter
            )
        return [Message("system", text[: self._max_chars])]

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
        """检索并渲染当前角色可见的长期记忆。

        先排除秘密、已衰减记录和 audience 不相交记录，再按查询/实体/目标打分。
        """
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
        if self._index is not None:
            allowed = {record.id: record for record in records}
            selected = [
                record
                for record in self._index.search(
                    role.id, query, limit=self._max_records * 2
                )
                if record.id in allowed
            ][: self._max_records]
        else:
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
        if not selected:
            return
        lines.append("[你记得]")
        for record in selected:
            source = _SOURCE_LABELS.get(record.source, record.source)
            when = f"，{record.game_time}" if record.game_time else ""
            lines.append(f"- （{source}{when}）{record.text}")


__all__ = ["MemoryContributor"]
