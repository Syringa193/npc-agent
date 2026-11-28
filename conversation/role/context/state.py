"""默认角色状态来源：场景、关系、情绪、目标、承诺与证据。

本组件只读取游戏视图中的 `_memory` 状态并渲染 VOLATILE 上下文，不存储记忆、
不执行检索。关系数值容忍非数字输入，其余字段按固定顺序输出。
"""

from __future__ import annotations

from typing import Any, TypedDict

from conversation.role.protocols import ContextContributor, ContextRolePort
from conversation.role.types import Message, StabilityTier


class RoleStateView(TypedDict, total=False):
    """游戏视图 _memory 槽的默认状态形状；具体语义仍由游戏侧拥有。"""

    time: str
    location: str
    present_roles: list[str] | tuple[str, ...]
    relationships: dict[str, dict[str, Any] | float]
    mood: dict[str, Any]
    goals: list[Any]
    promises: list[Any]
    evidence: list[str] | tuple[str, ...]
    secrets: list[dict[str, Any]]
    events: list[dict[str, Any]]
    summaries: list[dict[str, Any]] | dict[str, Any]


_RELATION_LABELS = {
    "trust": "信任",
    "warmth": "亲近",
    "fear": "畏惧",
    "respect": "敬重",
    "debt": "亏欠",
}


def _as_float(value: Any) -> float | None:
    """尽力转成 float；失败时返回 None。"""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class RoleStateContributor(ContextContributor):
    """把游戏视图 _memory 中的角色状态按固定顺序渲染为易变上下文。

    只读取当前角色已知视图，不访问世界全量状态；场景、关系、情绪、目标、承诺
    与证据各自拥有稳定标签，最终统一受字符预算限制。
    """

    source = "role_state"
    tier = StabilityTier.VOLATILE

    def __init__(self, *, max_chars: int = 800) -> None:
        """保存角色状态渲染长度上限。"""
        self._max_chars = max_chars

    def render(
        self,
        role: ContextRolePort,
        intent_kind: str,
        trigger: dict[str, Any],
        game_view: dict[str, Any] | None,
    ) -> list[Message]:
        """按固定顺序渲染易变状态。"""
        raw_view = (game_view or {}).get("_memory")
        view: RoleStateView = raw_view if isinstance(raw_view, dict) else {}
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

    def _render_scene(self, view: dict, lines: list[str]) -> None:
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

    def _render_relationships(self, view: dict, lines: list[str]) -> None:
        """渲染角色对相关人物的关系维度。

        字典形态只输出已知维度与标签，标量形态作为统一关系值；非法数值退回
        原始文本，避免状态渲染失败阻断整个回合。
        """
        relationships = view.get("relationships") or {}
        if not isinstance(relationships, dict) or not relationships:
            return
        lines.append("[你与他们的关系]")
        for target, values in sorted(
            relationships.items(), key=lambda item: str(item[0])
        ):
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

    def _render_mood(self, view: dict, lines: list[str]) -> None:
        """渲染当前情绪、强度与原因。"""
        mood = view.get("mood")
        if not isinstance(mood, dict) or not mood:
            return
        emotion = mood.get("emotion", "")
        intensity = _as_float(mood.get("intensity"))
        cause = mood.get("cause", "")
        text = f"{emotion}"
        if intensity is not None:
            text += f"（强度 {intensity:.1f}）"
        if cause:
            text += f"，原因：{cause}"
        lines.append("[你现在的情绪]")
        lines.append(f"- {text}")

    def _render_goals(self, view: dict, lines: list[str]) -> None:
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

    def _render_promises(self, view: dict, lines: list[str]) -> None:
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

    def _render_evidence(self, view: dict, lines: list[str]) -> None:
        """渲染角色已掌握的证据。"""
        evidence = view.get("evidence") or ()
        if not evidence:
            return
        lines.append("[你掌握的证据]")
        lines.extend(f"- {item}" for item in evidence)


__all__ = ["RoleStateContributor", "RoleStateView"]
