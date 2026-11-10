"""上下文组装器：收集各 Contributor 的块，按稳定性排序拼装。

排序规则：先按 StabilityTier（稳定在前、易变在后），同层按注册顺序。
当前玩家输入永远追加在最尾部。这样历史之前的前缀逐字节稳定，
每轮只有尾部变化，前缀缓存命中最大化。
"""

from typing import Any, Protocol

from npc_agent.conversation.session.session import NpcSession
from npc_agent.conversation.types.context import ContextBuild
from npc_agent.shared.context import ContextBlock, StabilityTier
from npc_agent.shared.events import PlayerSpoke
from npc_agent.shared.messages import Message


class ContextContributor(Protocol):
    """一个上下文来源。新增上下文元素 = 实现本协议并 register，核心零改动。"""

    source: str
    tier: StabilityTier

    def render(
        self, session: NpcSession, event: PlayerSpoke, state: dict[str, Any]
    ) -> list[Message]: ...


class ContextBuilder:
    def __init__(self) -> None:
        self._contributors: list[ContextContributor] = []

    def register(self, contributor: ContextContributor) -> None:
        self._contributors.append(contributor)

    def build(
        self, session: NpcSession, event: PlayerSpoke, state: dict[str, Any]
    ) -> ContextBuild:
        blocks: list[ContextBlock] = []
        # sorted 是稳定排序：同层级保持注册顺序
        for contributor in sorted(self._contributors, key=lambda c: c.tier):
            messages = contributor.render(session, event, state)
            if messages:
                blocks.append(
                    ContextBlock(contributor.source, contributor.tier, tuple(messages))
                )
        messages = [m for block in blocks for m in block.messages]
        messages.append(Message("user", event.text))  # 当前输入永远在尾部
        return ContextBuild(messages=messages, blocks=blocks)