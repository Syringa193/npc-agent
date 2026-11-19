"""角色只读视图：给激活策略、观测和外部读取使用。

视图是投影，不是状态仓库；策略不能通过它反向修改历史或队列。
"""

from dataclasses import dataclass

from npc_agent.conversation.role.card import RoleCard
from npc_agent.shared.start_mode import StartMode
from npc_agent.shared.llm_messages import Message


@dataclass(frozen=True)
class RoleView:
    card: RoleCard
    turn_count: int
    last_active_at: float | None
    history_tail: tuple[Message, ...] = ()
    start_mode: StartMode = StartMode.AUTO
    goals: tuple[str, ...] = ()

    @property
    def role_id(self) -> str:
        return self.card.id