"""会话管理：打开（自动从存档恢复历史）、获取、保存。"""

from npc_agent.conversation.types.character import CharacterCard
from npc_agent.shared.messages import Message

from .session import NpcSession
from .store import JsonSessionStore


class SessionManager:
    def __init__(self, store: JsonSessionStore) -> None:
        self._store = store
        self._sessions: dict[str, NpcSession] = {}

    def open(self, character: CharacterCard) -> NpcSession:
        if character.id not in self._sessions:
            history: list[Message] = self._store.load(character.id)
            self._sessions[character.id] = NpcSession(character, history)
        return self._sessions[character.id]

    def get(self, npc_id: str) -> NpcSession:
        return self._sessions[npc_id]

    def save(self, session: NpcSession) -> None:
        self._store.save(session.character.id, session.history)