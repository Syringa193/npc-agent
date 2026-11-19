"""上下文组装器：收集各 Contributor 的块，按稳定性排序拼装。

排序规则：先按 StabilityTier（稳定在前、易变在后），同层按注册顺序。
本次触发（直接对话/观察描述/内心目标）永远追加在最尾部。这样历史之前的
前缀逐字节稳定，每轮只有尾部变化，前缀缓存命中最大化。

全局 contributor 来自装配方；档案级 contributor 挂在 profile 上，实现
"这个角色额外知道什么"（职业知识、专长）而不用改核心。
"""

from typing import Any

from npc_agent.conversation.protocols import ContextRolePort
from npc_agent.conversation.role.context.trigger import render_trigger
from npc_agent.conversation.role.types import (
    ContextBuild,
    ContextContributor,
)
from npc_agent.shared.context_block import ContextBlock
from npc_agent.shared.intent import TurnIntent


class ContextBuilder:
    def __init__(self) -> None:
        self._contributors: list[ContextContributor] = []

    def register(self, contributor: ContextContributor) -> Any:
        self._contributors.append(contributor)

        def remove() -> None:
            if contributor in self._contributors:
                self._contributors.remove(contributor)

        return remove

    def build(
        self, role: ContextRolePort, intent: TurnIntent, game_view: dict[str, Any]
    ) -> ContextBuild:
        policy = role.profile.context
        contributors = list(self._contributors) + list(role.profile.contributors)
        if policy.allowed_sources is not None:
            allowed = set(policy.allowed_sources)
            contributors = [c for c in contributors if c.source in allowed]

        blocks: list[ContextBlock] = []
        # sorted 是稳定排序：同层级保持注册顺序
        for contributor in sorted(contributors, key=lambda c: c.tier):
            messages = contributor.render(role, intent, game_view)
            if messages:
                blocks.append(
                    ContextBlock(contributor.source, contributor.tier, tuple(messages))
                )

        trigger = render_trigger(intent)
        if policy.max_prompt_chars is not None:
            total = sum(b.char_count for b in blocks) + sum(
                len(m.content) for m in trigger
            )
            # 从最易变的尾部整块裁剪，保住稳定前缀；至少留一个块。
            while total > policy.max_prompt_chars and len(blocks) > 1:
                removed = blocks.pop()
                total -= removed.char_count

        messages = [m for block in blocks for m in block.messages]
        messages.extend(trigger)  # 本次触发永远在尾部
        return ContextBuild(messages=messages, blocks=blocks)
