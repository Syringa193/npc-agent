"""SillyTavern V2 角色卡导入：映射 RoleCard、开放字段与 character_book。

宿主负责解析 PNG/CharX 与持久化；这里只接受已经解出的 JSON 字典，并把
Tavern 专属字段放进 RoleCard.data["tavern"]，不把 ST 字段加入核心 RoleCard。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from conversation.role.types import RoleCard

from .world_info import WorldInfoBook, WorldInfoEntry

_LOGIC_NAMES = {
    0: "and_any",
    1: "not_all",
    2: "not_any",
    3: "and_all",
}
_POSITION_NAMES = {
    0: "before",
    1: "after",
    4: "depth",
}
_ROLE_NAMES = {
    0: "system",
    1: "user",
    2: "assistant",
}


@dataclass(frozen=True)
class TavernImport:
    """一次 V2 导入的结果：角色卡、世界书与未映射的开放字段。"""

    card: RoleCard
    world_info: WorldInfoBook
    extras: dict[str, Any] = field(default_factory=dict)


def _as_int(value: Any, default: int) -> int:
    """读取整数；布尔与非法值按默认值。"""
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_bool(value: Any, default: bool = False) -> bool:
    """读取布尔；缺失时按默认值。"""
    return default if value is None else bool(value)


def _string_tuple(value: Any) -> tuple[str, ...]:
    """把字符串数组收敛为去空元组。"""
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(
        text for text in (str(item).strip() for item in value) if text
    )


def _slug(value: str, fallback: str) -> str:
    """把角色名转成稳定 id；无法生成时使用兜底值。"""
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or fallback


def _logic_name(value: Any, *, numeric: bool) -> str:
    """把 ST 的 selectivLogic 数值或字符串归一为内部名称。"""
    if numeric or isinstance(value, int):
        return _LOGIC_NAMES.get(_as_int(value, 0), "and_any")
    name = str(value or "and_any").lower()
    return name if name in set(_LOGIC_NAMES.values()) else "and_any"


def _position_name(raw: Any, extensions: dict[str, Any]) -> str:
    """把 before_char/after_char 或 ST 数值位置归一为内部名称。"""
    value = extensions.get("position", raw)
    if isinstance(value, int) and not isinstance(value, bool):
        return _POSITION_NAMES.get(value, "after")
    name = str(value or "").lower()
    if name == "before_char":
        return "before"
    if name == "after_char":
        return "after"
    if name in {"before", "after", "depth"}:
        return name
    return "after"


def _role_name(value: Any) -> str:
    """把 ST 的 role 数值或字符串归一为消息角色。"""
    if isinstance(value, int) and not isinstance(value, bool):
        return _ROLE_NAMES.get(value, "system")
    name = str(value or "system").lower()
    return name if name in set(_ROLE_NAMES.values()) else "system"


def world_info_entry(
    raw: dict[str, Any], index: int
) -> WorldInfoEntry | None:
    """把一条 V2 character_book 条目转换为 WorldInfoEntry。"""
    content = str(raw.get("content") or "").strip()
    if not content:
        return None
    extensions = raw.get("extensions")
    extensions = extensions if isinstance(extensions, dict) else {}
    keys = _string_tuple(raw.get("keys") or raw.get("key"))
    secondary = _string_tuple(
        raw.get("secondary_keys") or raw.get("keysecondary")
    )
    enabled = raw.get("enabled")
    if enabled is None:
        enabled = not _as_bool(extensions.get("disable"), False)
    return WorldInfoEntry(
        id=str(raw.get("id", index)),
        content=content,
        keys=keys,
        secondary_keys=secondary,
        selective=_as_bool(raw.get("selective"), False),
        selective_logic=_logic_name(
            extensions.get("selectiveLogic", raw.get("selectiveLogic")),
            numeric=True,
        ),
        constant=_as_bool(raw.get("constant"), False),
        enabled=_as_bool(enabled, True),
        order=_as_int(
            raw.get("insertion_order", raw.get("order")), 100
        ),
        position=_position_name(raw.get("position"), extensions),
        depth=_as_int(extensions.get("depth"), 4),
        role=_role_name(extensions.get("role")),
        probability=_as_int(extensions.get("probability"), 100),
        sticky=_as_int(extensions.get("sticky"), 0),
        cooldown=_as_int(extensions.get("cooldown"), 0),
        delay=_as_int(extensions.get("delay"), 0),
        scan_depth=(
            _as_int(extensions["scan_depth"], 4)
            if extensions.get("scan_depth") is not None
            else None
        ),
        case_sensitive=_as_bool(
            extensions.get("case_sensitive"), False
        ),
        match_whole_words=_as_bool(
            extensions.get("match_whole_words"), False
        ),
        ignore_budget=_as_bool(
            extensions.get("ignore_budget"), False
        ),
        exclude_recursion=_as_bool(
            extensions.get("exclude_recursion"), False
        ),
        prevent_recursion=_as_bool(
            extensions.get("prevent_recursion"), False
        ),
    )


def _card_payload(payload: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """返回 (data 字段, 顶层元数据)；兼容裸卡与 V2 信封。"""
    data = payload.get("data")
    if isinstance(data, dict):
        return data, payload
    return payload, payload


def import_character_card(
    payload: dict[str, Any],
    *,
    card_id: str | None = None,
    max_tokens: int = 800,
    recursive: bool = True,
    max_recursion: int = 1,
) -> TavernImport:
    """导入一份已解析的 SillyTavern V2 角色卡。"""
    if not isinstance(payload, dict):
        raise ValueError("角色卡必须是 JSON 对象")
    data, envelope = _card_payload(payload)
    name = str(data.get("name") or "").strip()
    role_id = (
        str(card_id).strip()
        if card_id
        else str(data.get("id") or "").strip()
        or _slug(name, "tavern-role")
    )
    persona = str(
        data.get("description")
        or data.get("personality")
        or ""
    ).strip()
    extras: dict[str, Any] = {}
    for key in (
        "first_mes",
        "alternate_greetings",
        "group_only_greetings",
        "mes_example",
        "system_prompt",
        "post_history_instructions",
        "creator_notes",
        "creator",
        "character_version",
        "tags",
        "extensions",
        "depth_prompt",
    ):
        if key in data:
            extras[key] = data[key]
    if "spec" in envelope:
        extras["spec"] = envelope["spec"]
    if "spec_version" in envelope:
        extras["spec_version"] = envelope["spec_version"]
    card = RoleCard(
        id=role_id,
        name=name or role_id,
        persona=persona,
        data={"tavern": extras},
    )
    book_data = data.get("character_book")
    entries: list[WorldInfoEntry] = []
    if isinstance(book_data, dict):
        raw_entries = book_data.get("entries")
        if isinstance(raw_entries, list):
            for index, raw in enumerate(raw_entries):
                if not isinstance(raw, dict):
                    continue
                entry = world_info_entry(raw, index)
                if entry is not None:
                    entries.append(entry)
    book = WorldInfoBook(
        entries,
        max_tokens=max_tokens,
        recursive=recursive,
        max_recursion=max_recursion,
    )
    return TavernImport(card=card, world_info=book, extras=extras)


__all__ = ["TavernImport", "import_character_card", "world_info_entry"]
