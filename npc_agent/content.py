"""内容加载：世界观 / 角色卡是数据文件（策划直接改），不是代码。

这是“内容与代码分离”原则：改剧情改 JSON，改行为才写扩展。
"""

import json
from pathlib import Path
from typing import Any

from npc_agent.conversation.role.card import RoleCard


def load_world(content_dir: Path) -> dict[str, Any]:
    """读取 world.json: {"lore": "...", "initial_state": {...}}。"""
    return json.loads((Path(content_dir) / "world.json").read_text(encoding="utf-8"))


def load_role_cards(content_dir: Path) -> list[RoleCard]:
    """读取 content/roles/*.json，按文件名稳定排序。"""
    cards: list[RoleCard] = []
    for path in sorted((Path(content_dir) / "roles").glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        cards.append(
            RoleCard(
                id=data["id"],
                name=data["name"],
                persona=data["persona"],
                fallback_lines=data.get("fallback_lines", []),
                goals=data.get("goals", []),
                secrets=data.get("secrets", []),
                context_config=data.get("context", {}),
                queue_config=data.get("queue", {}),
                tool_config=data.get("tools", {}),
                plugin_config={
                    "activation": data.get("activation", {}),
                    "influence": data.get("influence", {}),
                },
            )
        )
    return cards
