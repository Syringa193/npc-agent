"""角色运行时的基础状态：激活三态、信箱与覆盖原语。

图只描述关系；角色是否激活、inbox 里有什么，属于 runtime 的瞬时协调状态。
"""

from __future__ import annotations

from dataclasses import replace
from enum import Enum

from npc_agent.conversation.graph.messages import GraphMessage


class ActivationState(Enum):
    IDLE = "idle"
    QUEUED = "queued"
    SPEAKING = "speaking"


class RoleState:
    def __init__(self, role_id: str, *, enabled: bool = True) -> None:
        self.id = role_id
        self.enabled = enabled
        self.state = ActivationState.IDLE
        self.inbox: list[GraphMessage] = []

    def activate(self) -> bool:
        if self.state is ActivationState.IDLE:
            self.state = ActivationState.QUEUED
            return True
        return False

    def receive(
        self,
        message: GraphMessage,
        *,
        keep: bool = True,
        activate: bool = False,
    ) -> None:
        if not keep:
            return
        if activate and not message.activate:
            message = replace(message, activate=True)
        self.inbox.append(message)
        if message.activate:
            if self.state is not ActivationState.IDLE:
                self.supersede("superseded")
            self.activate()

    def supersede(self, reason: str = "superseded") -> None:
        """RoleRuntime 扩展取消/重载；基础状态只表示覆盖语义。"""

    @property
    def inbox_has_activation(self) -> bool:
        return any(message.activate for message in self.inbox)

    def take_inbox(self) -> list[GraphMessage]:
        messages = self.inbox
        self.inbox = []
        return messages

    def consume_inbox(self, policy) -> list[GraphMessage]:
        batch = policy(self.id, list(self.inbox))
        if not batch:
            return []
        chosen = {id(message) for message in batch}
        self.inbox = [m for m in self.inbox if id(m) not in chosen]
        return batch

    def mark_speaking(self) -> None:
        self.state = ActivationState.SPEAKING

    def mark_idle(self) -> None:
        self.state = ActivationState.IDLE

    def snapshot(self) -> dict:
        return {
            "role_id": self.id,
            "state": self.state.value,
            "enabled": self.enabled,
            "inbox": len(self.inbox),
        }
