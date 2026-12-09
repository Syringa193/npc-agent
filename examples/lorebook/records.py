"""角色记忆记录模型：可衰减记忆与条件秘密。

MemoryRecord 保存来源、实体、地点、audience、时间和衰减参数；SecretRecord
根据信任度、证据与承诺状态决定是否可向玩家透露。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any


@dataclass
class MemoryRecord:
    """一条可检索、可衰减的记忆；由游戏事件或对话历史生成。"""

    id: str
    role_id: str
    kind: str
    text: str
    game_time: str = ""
    source: str = "witnessed"
    confidence: float = 1.0
    importance: int = 3
    entities: tuple[str, ...] = ()
    location: str = ""
    audience: tuple[str, ...] = ()
    secret: bool = False
    tags: tuple[str, ...] = ()
    valence: float = 0.0
    time_index: float = 0.0
    decay_per_day: float = 0.0
    pinned: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MemoryRecord":
        """从存档字典恢复记忆记录。"""
        return cls(
            id=str(data["id"]),
            role_id=str(data["role_id"]),
            kind=str(data.get("kind", "perception")),
            text=str(data.get("text", "")),
            game_time=str(data.get("game_time", "")),
            source=str(data.get("source", "witnessed")),
            confidence=float(data.get("confidence", 1.0)),
            importance=int(data.get("importance", 3)),
            entities=tuple(str(item) for item in (data.get("entities") or ())),
            location=str(data.get("location", "")),
            audience=tuple(str(item) for item in (data.get("audience") or ())),
            secret=bool(data.get("secret", False)),
            tags=tuple(str(item) for item in (data.get("tags") or ())),
            valence=float(data.get("valence", 0.0)),
            time_index=float(data.get("time_index", 0.0)),
            decay_per_day=float(data.get("decay_per_day", 0.0)),
            pinned=bool(data.get("pinned", False)),
        )

    def effective_importance(self, current_time_index: float = 0.0) -> float:
        """按时间衰减计算当前有效重要性；pinned 记录不衰减。"""
        if self.pinned or self.decay_per_day <= 0:
            return float(self.importance)
        age = max(0.0, current_time_index - self.time_index)
        return max(0.0, self.importance - self.decay_per_day * age)

    def to_dict(self) -> dict[str, Any]:
        """序列化为 JSON 兼容字典。"""
        return {
            "id": self.id,
            "role_id": self.role_id,
            "kind": self.kind,
            "text": self.text,
            "game_time": self.game_time,
            "source": self.source,
            "confidence": self.confidence,
            "importance": self.importance,
            "entities": list(self.entities),
            "location": self.location,
            "audience": list(self.audience),
            "secret": self.secret,
            "tags": list(self.tags),
            "valence": self.valence,
            "time_index": self.time_index,
            "decay_per_day": self.decay_per_day,
            "pinned": self.pinned,
        }


@dataclass
class SecretRecord:
    """一条受信任度、证据与承诺门控的秘密。"""

    id: str
    role_id: str
    text: str
    min_trust: float | None = None
    public_version: str = ""
    requires_evidence: tuple[str, ...] = ()
    requires_promise: str = ""
    revealed: bool = False
    revealed_to: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, role_id: str, data: dict[str, Any]) -> "SecretRecord":
        """从游戏视图中的秘密配置构造记录。"""
        return cls(
            id=str(data.get("id", "")),
            role_id=role_id,
            text=str(data.get("text", "")),
            min_trust=(
                float(data["min_trust"])
                if data.get("min_trust") is not None
                else None
            ),
            public_version=str(data.get("public_version", "")),
            requires_evidence=tuple(
                str(item) for item in (data.get("requires_evidence") or ())
            ),
            requires_promise=str(data.get("requires_promise", "")),
            revealed=bool(data.get("revealed", False)),
            revealed_to=tuple(
                str(item) for item in (data.get("revealed_to") or ())
            ),
            tags=tuple(str(item) for item in (data.get("tags") or ())),
        )

    @staticmethod
    def _promise_active(
        promises: Iterable[dict[str, Any]], required: str
    ) -> bool:
        """判断指定承诺是否仍处于 pending/kept 状态。"""
        for promise in promises:
            if not isinstance(promise, dict):
                continue
            key = str(promise.get("id") or promise.get("text") or "")
            if key == required and str(promise.get("status", "")) in (
                "pending",
                "kept",
            ):
                return True
        return False

    def can_reveal(
        self,
        trust: float,
        evidence: set[str],
        promises: Iterable[dict[str, Any]] = (),
    ) -> bool:
        """判断当前是否可向玩家透露该秘密。

        已经透露过则保持放行；否则最低信任、全部证据与有效承诺必须同时满足。
        承诺只接受 pending/kept，破裂或未知状态都不能绕过证据门控。
        """
        if self.revealed or "player" in self.revealed_to:
            return True
        if self.min_trust is not None and trust < self.min_trust:
            return False
        if not set(self.requires_evidence).issubset(evidence):
            return False
        if self.requires_promise and not self._promise_active(
            promises, self.requires_promise
        ):
            return False
        return True


__all__ = ["MemoryRecord", "SecretRecord"]
