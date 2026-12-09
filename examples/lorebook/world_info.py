"""World Info 示例插件：关键词条目、激活状态与 VOLATILE 上下文注入。

这是 ST 世界书的最小可迁移实现：常量/关键词/次级逻辑、概率、顺序、预算、
sticky/cooldown/delay、扫描深度与一轮递归。所有状态只属于示例插件；权威
事实仍是角色历史与游戏视图，条目内容只进入本轮上下文，不写回 Store。
"""

from __future__ import annotations

import random
import re
from dataclasses import dataclass, field
from typing import Any

from conversation.role.protocols import ContextContributor, ContextRolePort
from conversation.role.types import (
    HeuristicTokenCounter,
    Message,
    StabilityTier,
    TrustLevel,
    trigger_text,
)

_SELECTIVE_LOGICS = frozenset(
    {"and_any", "and_all", "not_any", "not_all"}
)
_MESSAGE_ROLES = frozenset({"system", "user", "assistant"})


@dataclass(frozen=True)
class WorldInfoEntry:
    """一条世界书条目；字段与 ST V2 character_book 的常用子集对齐。"""

    id: str
    content: str
    keys: tuple[str, ...] = ()
    secondary_keys: tuple[str, ...] = ()
    selective: bool = False
    selective_logic: str = "and_any"
    constant: bool = False
    enabled: bool = True
    order: int = 100
    position: str = "after"
    depth: int = 4
    role: str = "system"
    probability: int = 100
    sticky: int = 0
    cooldown: int = 0
    delay: int = 0
    scan_depth: int | None = None
    case_sensitive: bool = False
    match_whole_words: bool = False
    ignore_budget: bool = False
    exclude_recursion: bool = False
    prevent_recursion: bool = False

    def __post_init__(self) -> None:
        """收敛枚举与数值字段，避免外部内容把类型错误带进扫描。"""
        logic = str(self.selective_logic or "and_any").lower()
        role = str(self.role or "system").lower()
        position = str(self.position or "after").lower()
        object.__setattr__(
            self,
            "selective_logic",
            logic if logic in _SELECTIVE_LOGICS else "and_any",
        )
        object.__setattr__(
            self,
            "role",
            role if role in _MESSAGE_ROLES else "system",
        )
        object.__setattr__(
            self,
            "position",
            position if position in {"before", "after", "depth"} else "after",
        )
        object.__setattr__(self, "order", int(self.order))
        object.__setattr__(self, "depth", max(0, int(self.depth)))
        object.__setattr__(
            self,
            "probability",
            min(100, max(0, int(self.probability))),
        )
        object.__setattr__(self, "sticky", max(0, int(self.sticky)))
        object.__setattr__(self, "cooldown", max(0, int(self.cooldown)))
        object.__setattr__(self, "delay", max(0, int(self.delay)))
        if self.scan_depth is not None:
            object.__setattr__(
                self, "scan_depth", max(0, int(self.scan_depth))
            )


@dataclass
class WorldInfoState:
    """单角色的计时效果状态；只由示例插件持有，可随宿主存档。"""

    sticky: dict[str, int] = field(default_factory=dict)
    cooldown: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """序列化为 JSON 兼容字典。"""
        return {
            "sticky": dict(sorted(self.sticky.items())),
            "cooldown": dict(sorted(self.cooldown.items())),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "WorldInfoState":
        """从存档字典恢复状态；非法计数器按 0。"""
        data = data or {}
        state = cls()
        for name in ("sticky", "cooldown"):
            raw = data.get(name)
            if not isinstance(raw, dict):
                continue
            values = getattr(state, name)
            for entry_id, value in raw.items():
                if isinstance(value, bool) or not isinstance(value, int):
                    continue
                if value > 0:
                    values[str(entry_id)] = value
        return state


class WorldInfoBook:
    """一组世界书条目的确定性激活器；概率随机源可注入以便测试。"""

    def __init__(
        self,
        entries: list[WorldInfoEntry] | tuple[WorldInfoEntry, ...],
        *,
        max_tokens: int = 800,
        recursive: bool = True,
        max_recursion: int = 1,
        rng: random.Random | None = None,
        token_counter: HeuristicTokenCounter | None = None,
    ) -> None:
        """保存条目、预算、递归上限与随机源。"""
        self._entries = tuple(entries)
        self._by_id = {entry.id: entry for entry in self._entries}
        self._max_tokens = max(0, int(max_tokens))
        self._recursive = bool(recursive)
        self._max_recursion = max(0, int(max_recursion))
        self._rng = rng or random.Random()
        self._token_counter = token_counter or HeuristicTokenCounter()

    @property
    def entries(self) -> tuple[WorldInfoEntry, ...]:
        """返回全部条目。"""
        return self._entries

    def activate(
        self,
        trigger: str,
        recent: tuple[str, ...] = (),
        *,
        history_count: int = 0,
        state: WorldInfoState | None = None,
    ) -> list[WorldInfoEntry]:
        """扫描一次并返回本轮激活条目；按 sticky、order 降序与 id 排序。"""
        state = state or WorldInfoState()
        active: dict[str, WorldInfoEntry] = {}
        sticky = {
            entry_id
            for entry_id, remaining in state.sticky.items()
            if remaining > 0
        }
        cooldown = {
            entry_id
            for entry_id, remaining in state.cooldown.items()
            if remaining > 0
        }
        failed_probability: set[str] = set()
        recursion_text = ""
        for round_no in range(self._max_recursion + 1):
            candidates: list[WorldInfoEntry] = []
            for entry in self._entries:
                if (
                    not entry.enabled
                    or entry.id in active
                    or entry.id in failed_probability
                ):
                    continue
                if entry.id in cooldown:
                    continue
                if entry.delay and history_count < entry.delay:
                    continue
                if round_no > 0 and entry.exclude_recursion:
                    continue
                text = self._scan_text(entry, trigger, recent)
                if recursion_text:
                    text = f"{text}\n{recursion_text}"
                if (
                    entry.id in sticky
                    or entry.constant
                    or self._entry_matches(entry, text)
                ):
                    candidates.append(entry)
            candidates.sort(
                key=lambda entry: (
                    0 if entry.id in sticky else 1,
                    -entry.order,
                    entry.id,
                )
            )
            new_entries: list[WorldInfoEntry] = []
            for entry in candidates:
                if entry.id not in sticky and not self._roll(entry):
                    failed_probability.add(entry.id)
                    continue
                active[entry.id] = entry
                new_entries.append(entry)
            if (
                not self._recursive
                or not new_entries
                or round_no >= self._max_recursion
            ):
                break
            recursion_text = "\n".join(
                entry.content
                for entry in new_entries
                if not entry.prevent_recursion
            )
            if not recursion_text:
                break
        ordered = sorted(
            active.values(),
            key=lambda entry: (
                0 if entry.id in sticky else 1,
                -entry.order,
                entry.id,
            ),
        )
        selected = self._fit_budget(ordered)
        self._advance_state(state, selected, sticky)
        return selected

    def _scan_text(
        self,
        entry: WorldInfoEntry,
        trigger: str,
        recent: tuple[str, ...],
    ) -> str:
        """按条目扫描深度拼接触发文本与最近历史。"""
        depth = len(recent) if entry.scan_depth is None else entry.scan_depth
        window = recent[-depth:] if depth > 0 else ()
        return "\n".join((trigger, *window))

    def _entry_matches(self, entry: WorldInfoEntry, text: str) -> bool:
        """判断主键与次级键逻辑是否命中。"""
        if entry.constant:
            return True
        if not entry.keys:
            return False
        if not any(self._match_key(key, text, entry) for key in entry.keys):
            return False
        if not entry.selective or not entry.secondary_keys:
            return True
        matches = [
            self._match_key(key, text, entry)
            for key in entry.secondary_keys
        ]
        logic = entry.selective_logic
        if logic == "and_all":
            return all(matches)
        if logic == "not_any":
            return not any(matches)
        if logic == "not_all":
            return not all(matches)
        return any(matches)

    @staticmethod
    def _match_key(
        key: str, text: str, entry: WorldInfoEntry
    ) -> bool:
        """匹配一个主/次键；/pattern/ 按正则，其余按字面量。"""
        if not key:
            return False
        raw = key[1:-1] if len(key) > 2 and key.startswith("/") and key.endswith("/") else key
        flags = 0 if entry.case_sensitive else re.IGNORECASE
        if raw != key:
            try:
                return re.search(raw, text, flags) is not None
            except re.error:
                raw = key
        needle = raw if entry.case_sensitive else raw.lower()
        haystack = text if entry.case_sensitive else text.lower()
        if entry.match_whole_words:
            pattern = (
                r"(?<![A-Za-z0-9_])"
                + re.escape(needle)
                + r"(?![A-Za-z0-9_])"
            )
            return re.search(pattern, text, flags) is not None
        return needle in haystack

    def _roll(self, entry: WorldInfoEntry) -> bool:
        """按概率掷骰；100% 与 sticky 命中不消耗随机数。"""
        if entry.probability >= 100:
            return True
        return self._rng.random() * 100 < entry.probability

    def _fit_budget(
        self, entries: list[WorldInfoEntry]
    ) -> list[WorldInfoEntry]:
        """按顺序装入预算；ignore_budget 条目始终后置保留。"""
        kept: list[WorldInfoEntry] = []
        deferred: list[WorldInfoEntry] = []
        used = 0
        for entry in entries:
            cost = self._token_counter.estimate(entry.content)
            if entry.ignore_budget:
                deferred.append(entry)
                continue
            if self._max_tokens and used + cost > self._max_tokens:
                continue
            kept.append(entry)
            used += cost
        return kept + deferred

    def _advance_state(
        self,
        state: WorldInfoState,
        selected: list[WorldInfoEntry],
        sticky_before: set[str],
    ) -> None:
        """推进 sticky/cooldown 计时；只为本轮新激活条目续期。"""
        ended_sticky: list[str] = []
        for entry_id in list(state.sticky):
            remaining = state.sticky[entry_id] - 1
            if remaining > 0:
                state.sticky[entry_id] = remaining
                continue
            state.sticky.pop(entry_id, None)
            ended_sticky.append(entry_id)
        for entry_id in list(state.cooldown):
            remaining = state.cooldown[entry_id] - 1
            if remaining > 0:
                state.cooldown[entry_id] = remaining
            else:
                state.cooldown.pop(entry_id, None)
        for entry_id in ended_sticky:
            entry = self._by_id.get(entry_id)
            if entry is not None and entry.cooldown:
                state.cooldown[entry_id] = entry.cooldown
        for entry in selected:
            if entry.sticky and entry.id not in sticky_before:
                state.sticky[entry.id] = max(
                    state.sticky.get(entry.id, 0), entry.sticky
                )


class WorldInfoContributor(ContextContributor):
    """把世界书激活结果渲染为 VOLATILE 系统块。"""

    source = "world_info"
    tier = StabilityTier.VOLATILE
    trust = TrustLevel.GAME
    order = 30

    def __init__(
        self,
        book: WorldInfoBook,
        *,
        history_scan: int = 4,
        trust: TrustLevel | None = None,
    ) -> None:
        """绑定世界书、历史扫描窗口与可选信任级别。"""
        self._book = book
        self._history_scan = max(0, int(history_scan))
        self._states: dict[str, WorldInfoState] = {}
        if trust is not None:
            self.trust = trust

    @property
    def book(self) -> WorldInfoBook:
        """返回当前世界书。"""
        return self._book

    def state(self, role_id: str) -> WorldInfoState:
        """返回某角色的计时状态；不存在时创建。"""
        return self._states.setdefault(role_id, WorldInfoState())

    def render(
        self,
        role: ContextRolePort,
        trigger: dict,
    ) -> list[Message]:
        """按本轮触发文本与最近历史激活条目。"""
        history = role.history_snapshot()
        recent = tuple(
            entry.text for entry in history if entry.text
        )
        scan = recent[-self._history_scan :] if self._history_scan else ()
        active = self._book.activate(
            trigger_text(trigger),
            scan,
            history_count=len(history),
            state=self.state(role.id),
        )
        return [Message(entry.role, entry.content) for entry in active]

    def clear(self, role_id: str | None = None) -> None:
        """清除一个或全部角色的计时状态。"""
        if role_id is None:
            self._states.clear()
        else:
            self._states.pop(role_id, None)


def install_world_info(
    host: Any,
    book: WorldInfoBook,
    *,
    history_scan: int = 4,
    trust: TrustLevel | None = None,
) -> WorldInfoContributor:
    """向宿主注册世界书 contributor；host 需提供 register_context_source。"""
    contributor = WorldInfoContributor(
        book, history_scan=history_scan, trust=trust
    )
    host.register_context_source(contributor)
    return contributor


__all__ = [
    "WorldInfoBook",
    "WorldInfoContributor",
    "WorldInfoEntry",
    "WorldInfoState",
    "install_world_info",
]
