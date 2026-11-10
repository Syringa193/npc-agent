"""内容加载：世界观 / 角色卡是数据文件（策划直接改），不是代码。

这是"内容与代码分离"原则：改剧情改 JSON，改行为才写扩展。
"""

import json
from pathlib import Path
from typing import Any

from npc_agent.conversation.types.character import CharacterCard


def load_world(content_dir: Path) -> dict[str, Any]:
    """world.json: {"lore": "...", "initial_state": {...}}"""
    return json.loads((Path(content_dir) / "world.json").read_text(encoding="utf-8"))


def load_characters(content_dir: Path) -> list[CharacterCard]:
    characters = []
    for path in sorted((Path(content_dir) / "characters").glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        characters.append(
            CharacterCard(
                id=data["id"],
                name=data["name"],
                persona=data["persona"],
                fallback_lines=data.get("fallback_lines", []),
            )
        )
    return characters