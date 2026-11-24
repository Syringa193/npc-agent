"""默认记忆的上下文来源：检索注入、秘密门控与角色状态渲染。"""

from __future__ import annotations

from typing import Any

from conversation.role.context.trigger import trigger_text
from conversation.role.protocols import ContextRolePort
from conversation.role.types import ContextContributor
from conversation.types import StabilityTier
from conversation.types import Message

from .memory_records import MemoryRecord, SecretRecord
from .memory_retrieval import query_text, score_record
from .memory_store import MemoryStore
from .memory_sync import memory_view, sync_store

_RELATION_LABELS = {
    "trust": "信任",
    "warmth": "亲近",
    "fear": "畏惧",
    "respect": "敬重",
    "debt": "亏欠",
}

_SOURCE_LABELS = {
    "witnessed": "亲眼",
    "heard": "听说",
    "rumor": "谣言",
    "read": "读到",
    "inferred": "推断",
    "summary": "摘要",
}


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
    ) -> None:
        """保存记忆存储与检索渲染参数。"""
        self._store = store
        self._max_records = max_records
        self._max_chars = max_chars
        self._include_dialogue = include_dialogue
        self.last_selected: dict[str, tuple[MemoryRecord, ...]] = {}

    def render(
        self,
        role: ContextRolePort,
        intent_kind: str,
        trigger: dict[str, Any],
        game_view: dict[str, Any] | None,
    ) -> list[Message]:
        """同步新记忆后渲染秘密与检索结果。"""
        view = memory_view(game_view)
        sync_store(self._store, role.id, role.history, view)
        lines: list[str] = []
        self._render_secrets(role.id, view, lines)
        self._render_memories(role, trigger_text(trigger), view, lines)
        if not lines:
            return []
        return [Message("system", "\n".join(lines)[: self._max_chars])]

    def _render_secrets(
        self, role_id: str, view: dict[str, Any], lines: list[str]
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
        trigger_text: str,
        view: dict[str, Any],
        lines: list[str],
    ) -> None:
        """检索并渲染长期记忆，同时记录本次选择供观测。"""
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

        query = query_text(trigger_text)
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


class RoleStateContributor(ContextContributor):
    """把场景、关系、情绪、目标、承诺与证据渲染到上下文尾部。"""

    source = "role_state"
    tier = StabilityTier.VOLATILE

    def __init__(self, *, max_chars: int = 800) -> None:
        """保存渲染长度上限。"""
        self._max_chars = max_chars

    def render(
        self,
        role: ContextRolePort,
        intent_kind: str,
        trigger: dict[str, Any],
        game_view: dict[str, Any] | None,
    ) -> list[Message]:
        """按固定顺序渲染易变状态。"""
        view = memory_view(game_view)
        if not view:
            return []
        lines: list[str] = []
        self._render_scene(view, lines)
        self._render_relationships(view, lines)
        self._render_mood(view, lines)
        self._render_goals(view, lines)
        self._render_promises(view, lines)
        self._render_evidence(view, lines)
        if not lines:
            return []
        return [Message("system", "\n".join(lines)[: self._max_chars])]

    def _render_scene(self, view: dict[str, Any], lines: list[str]) -> None:
        """渲染时间、地点与在场角色。"""
        parts = []
        if view.get("time"):
            parts.append(f"时间：{view['time']}")
        if view.get("location"):
            parts.append(f"地点：{view['location']}")
        if view.get("present_roles"):
            parts.append("在场：" + "、".join(str(r) for r in view["present_roles"]))
        if parts:
            lines.append("[当前场景]")
            lines.extend(f"- {part}" for part in parts)

    def _render_relationships(self, view: dict[str, Any], lines: list[str]) -> None:
        """渲染角色对相关人物的关系维度。"""
        relationships = view.get("relationships") or {}
        if not isinstance(relationships, dict) or not relationships:
            return
        lines.append("[你与他们的关系]")
        for target, values in relationships.items():
            if isinstance(values, dict):
                dims = []
                for key, label in _RELATION_LABELS.items():
                    if key in values:
                        number = _as_float(values[key])
                        if number is not None:
                            dims.append(f"{label} {number:.1f}")
                tags = values.get("tags") or ()
                if tags:
                    dims.append("标签：" + "、".join(str(t) for t in tags))
                text = "，".join(dims) if dims else "关系未定"
            else:
                number = _as_float(values)
                text = f"{number:.2f}" if number is not None else str(values)
            lines.append(f"- 对{target}：{text}")

    def _render_mood(self, view: dict[str, Any], lines: list[str]) -> None:
        """渲染当前情绪、强度与原因。"""
        mood = view.get("mood")
        if not isinstance(mood, dict) or not mood:
            return
        emotion = mood.get("emotion", "")
        intensity = mood.get("intensity")
        cause = mood.get("cause", "")
        text = f"{emotion}"
        if intensity is not None:
            text += f"（强度 {float(intensity):.1f}）"
        if cause:
            text += f"，原因：{cause}"
        lines.append("[你现在的情绪]")
        lines.append(f"- {text}")

    def _render_goals(self, view: dict[str, Any], lines: list[str]) -> None:
        """渲染当前目标、优先级与状态。"""
        goals = view.get("goals") or ()
        if not goals:
            return
        lines.append("[你当前的目标]")
        for goal in goals:
            if isinstance(goal, dict):
                text = str(goal.get("text", ""))
                priority = goal.get("priority")
                status = goal.get("status")
                extra = []
                if priority is not None:
                    extra.append(f"优先级 {priority}")
                if status:
                    extra.append(str(status))
                lines.append(
                    f"- {text}" + (f"（{'，'.join(extra)}）" if extra else "")
                )
            else:
                lines.append(f"- {goal}")

    def _render_promises(self, view: dict[str, Any], lines: list[str]) -> None:
        """渲染角色当前承诺及状态。"""
        promises = view.get("promises") or ()
        if not promises:
            return
        lines.append("[你的承诺]")
        for promise in promises:
            if isinstance(promise, dict):
                target = promise.get("with", "对方")
                text = promise.get("text", "")
                status = promise.get("status", "")
                lines.append(f"- 对{target}：{text}（{status}）")
            else:
                lines.append(f"- {promise}")

    def _render_evidence(self, view: dict[str, Any], lines: list[str]) -> None:
        """渲染角色已掌握的证据。"""
        evidence = view.get("evidence") or ()
        if not evidence:
            return
        lines.append("[你掌握的证据]")
        lines.extend(f"- {item}" for item in evidence)


def _as_float(value: Any) -> float | None:
    """尽力转成 float；失败返回 None。"""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _trust(view: dict[str, Any], target: str) -> float:
    """读取角色对某目标的信任值；缺失按 0 处理。"""
    relationships = view.get("relationships") or {}
    values = relationships.get(target) if isinstance(relationships, dict) else None
    if isinstance(values, dict):
        number = _as_float(values.get("trust", 0.0))
        return number if number is not None else 0.0
    return 0.0


__all__ = ["MemoryContributor", "RoleStateContributor"]
