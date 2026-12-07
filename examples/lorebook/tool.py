"""只读 recall 工具：按角色检索记忆，并执行每回合预算、冷却与知识边界。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from conversation.role.types import ToolCall, ToolResult, TurnStarted

from .index import LorebookIndex
from .records import MemoryRecord


class RecallTool:
    """把 BM25 检索包装成只读工具，不直接暴露 secret 或跨角色记录。"""

    def __init__(
        self,
        index: LorebookIndex,
        *,
        view_provider: Callable[[str], dict[str, Any]] | None = None,
        max_results: int = 4,
        max_chars: int = 1200,
        max_calls_per_turn: int = 2,
        cooldown_turns: int = 0,
    ) -> None:
        """保存索引、视图来源、结果预算与回合配额。"""
        self._index = index
        self._view_provider = view_provider or (lambda role_id: {})
        self._max_results = max(1, int(max_results))
        self._max_chars = max(1, int(max_chars))
        self._max_calls_per_turn = max(0, int(max_calls_per_turn))
        self._cooldown_turns = max(0, int(cooldown_turns))
        self._turn_seq: dict[str, int] = {}
        self._calls: dict[str, int] = {}
        self._last_turn: dict[str, int] = {}

    def install(self, api: Any) -> None:
        """向表层 PluginAPI 注册 recall 工具。"""
        api.register_tool(
            "recall",
            self._execute,
            description="按当前角色记忆检索相关片段；只读，不改变记忆。",
            schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "minLength": 1},
                    "scope": {"type": "string"},
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": self._max_results,
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        )

    def on_turn_started(self, event: TurnStarted) -> None:
        """每个角色进入新回合时重置本回合调用次数。"""
        self._turn_seq[event.role_id] = event.turn_seq
        self._calls[event.role_id] = 0

    async def _execute(self, call: ToolCall, role_id: str) -> ToolResult:
        """执行一次有预算和冷却的检索。"""
        current = self._turn_seq.get(role_id, 0)
        last = self._last_turn.get(role_id)
        if (
            last is not None
            and current > last
            and current - last <= self._cooldown_turns
        ):
            return ToolResult(call.call_id, False, error="recall_cooldown")
        if self._calls.get(role_id, 0) >= self._max_calls_per_turn:
            return ToolResult(call.call_id, False, error="recall_budget")
        query = str(call.arguments.get("query", "")).strip()
        if not query:
            return ToolResult(call.call_id, False, error="empty_query")
        limit = min(
            self._max_results,
            max(1, int(call.arguments.get("limit", self._max_results))),
        )
        scope = str(call.arguments.get("scope", "")).strip()
        view = self._view_provider(role_id)
        records = self._visible(
            self._index.search(role_id, query, limit=self._max_results * 2),
            view,
            scope,
        )[:limit]
        self._calls[role_id] = self._calls.get(role_id, 0) + 1
        self._last_turn[role_id] = current
        return ToolResult(
            call.call_id,
            True,
            {
                "results": self._render(records),
                "scope": scope or "all",
                "remaining_calls": max(
                    0, self._max_calls_per_turn - self._calls[role_id]
                ),
            },
        )

    def _visible(
        self,
        records: list[MemoryRecord],
        view: dict[str, Any],
        scope: str,
    ) -> list[MemoryRecord]:
        """按秘密、audience、有效重要度与 scope 过滤召回结果。"""
        present = set(view.get("present_roles") or ())
        current_index = float(view.get("time_index", 0.0))
        visible: list[MemoryRecord] = []
        for record in records:
            if record.secret or record.effective_importance(current_index) <= 0:
                continue
            if record.audience and not (present & set(record.audience)):
                continue
            if scope and scope != "all" and record.kind != scope:
                continue
            visible.append(record)
        return visible

    def _render(self, records: list[MemoryRecord]) -> list[dict[str, Any]]:
        """把记录压成受字符预算约束的稳定结果片段。"""
        results: list[dict[str, Any]] = []
        used = 0
        for record in records:
            remaining = self._max_chars - used
            if remaining <= 0:
                break
            text = record.text[:remaining]
            if not text:
                break
            results.append(
                {
                    "id": record.id,
                    "kind": record.kind,
                    "text": text,
                    "game_time": record.game_time,
                    "source": record.source,
                }
            )
            used += len(text)
        return results


__all__ = ["RecallTool"]
