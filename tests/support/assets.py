"""内容资产加载：世界设定与角色卡是 JSON 数据，不是代码。"""

import json
from pathlib import Path
from typing import Any

from conversation.role.types import RoleCard


def load_world(content_dir: Path) -> dict[str, Any]:
    """读取 world.json: {"lore": "...", "initial_state": {...}}。"""
    return json.loads((Path(content_dir) / "world.json").read_text(encoding="utf-8"))


def load_role_cards(content_dir: Path) -> list[RoleCard]:
    """读取内容目录下的 roles/*.json，按文件名稳定排序。"""
    cards: list[RoleCard] = []
    for path in sorted((Path(content_dir) / "roles").glob("*.json")):
        raw = json.loads(path.read_text(encoding="utf-8"))
        known = {
            "id",
            "name",
            "persona",
            "data",
            "fallback_lines",
            "goals",
            "secrets",
            "context",
            "tools",
            "activation",
            "influence",
        }
        cards.append(
            RoleCard(
                id=raw["id"],
                name=raw["name"],
                persona=raw["persona"],
                data={
                    **{
                        key: value
                        for key, value in raw.items()
                        if key not in known
                    },
                    **dict(raw.get("data") or {}),
                },
                fallback_lines=tuple(raw.get("fallback_lines", [])),
                goals=tuple(raw.get("goals", [])),
                secrets=tuple(raw.get("secrets", [])),
                context_config=raw.get("context", {}),
                tool_config=raw.get("tools", {}),
                plugin_config={
                    "activation": raw.get("activation", {}),
                    "influence": raw.get("influence", {}),
                },
            )
        )
    return cards
