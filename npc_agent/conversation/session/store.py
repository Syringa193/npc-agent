"""历史持久化：demo 用本地 JSON 文件，对应"游戏存档侧拥有历史"的决策。

真正接入游戏时，把这里换成存档系统的读写实现即可，其余层无感。
"""

import json
from pathlib import Path

from npc_agent.shared.messages import Message


class JsonSessionStore:
    def __init__(self, directory: Path) -> None:
        self._dir = Path(directory)
        self._dir.mkdir(parents=True, exist_ok=True)

    def _path(self, npc_id: str) -> Path:
        return self._dir / f"{npc_id}.json"

    def load(self, npc_id: str) -> list[Message]:
        path = self._path(npc_id)
        if not path.exists():
            return []
        data = json.loads(path.read_text(encoding="utf-8"))
        return [Message(m["role"], m["content"]) for m in data]

    def save(self, npc_id: str, history: list[Message]) -> None:
        data = [{"role": m.role, "content": m.content} for m in history]
        self._path(npc_id).write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )