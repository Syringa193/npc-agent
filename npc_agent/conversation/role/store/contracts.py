"""角色存档协议与纯数据记录：游戏侧实现 RoleStore 即可恢复历史。

store 只认纯数据：历史消息 + 启动模式。长期记忆等扩展状态由开发者自行
持久化（hooks/contributor），核心存档不内置。
"""

from dataclasses import dataclass, field
from typing import Protocol

from npc_agent.shared.llm_messages import Message

ROLE_RECORD_VERSION = 4


@dataclass
class RoleRecord:
    history: list[Message] = field(default_factory=list)
    version: int = ROLE_RECORD_VERSION
    saved_at: float | None = None
    start_mode: str | None = None


class RoleStore(Protocol):
    """存档侧协议：游戏把自己的 save/load 实现成这个接口即可恢复历史。"""

    def load(self, role_id: str) -> RoleRecord: ...

    def save(
        self,
        role_id: str,
        history: list[Message],
        start_mode: str | None = None,
    ) -> None: ...