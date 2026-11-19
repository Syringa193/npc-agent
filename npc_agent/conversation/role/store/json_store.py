"""本地 JSON 存档实现：每个角色一个文件，写入原子化。

形如 {"version", "saved_at", "history", "start_mode"}；接真实游戏时
换成存档系统实现，其余层无感。写入用 temp + os.replace，写一半崩溃不会
损坏旧存档；demo 级文件很小，同步写可接受。
"""

import json
import os
import time
from pathlib import Path

from npc_agent.conversation.role.store.contracts import (
    ROLE_RECORD_VERSION,
    RoleRecord,
)
from npc_agent.shared.llm_messages import Message


class JsonRoleStore:
    def __init__(self, directory: Path) -> None:
        self._dir = Path(directory)
        self._dir.mkdir(parents=True, exist_ok=True)

    def _path(self, role_id: str) -> Path:
        return self._dir / f"{role_id}.json"

    def load(self, role_id: str) -> RoleRecord:
        path = self._path(role_id)
        if not path.exists():
            return RoleRecord()
        data = json.loads(path.read_text(encoding="utf-8"))
        return RoleRecord(
            history=[
                Message(m["role"], m["content"]) for m in data.get("history", [])
            ],
            version=int(data.get("version", ROLE_RECORD_VERSION)),
            saved_at=data.get("saved_at"),
            start_mode=data.get("start_mode"),
        )

    def save(
        self,
        role_id: str,
        history: list[Message],
        start_mode: str | None = None,
    ) -> None:
        data = {
            "version": ROLE_RECORD_VERSION,
            "saved_at": time.time(),
            "history": [
                {"role": m.role, "content": m.content} for m in history
            ],
            "start_mode": start_mode,
        }
        path = self._path(role_id)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(tmp, path)