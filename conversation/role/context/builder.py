"""上下文策略与组装器：策略描述怎么组织上下文，组装器按策略收集块。

排序规则：先按 StabilityTier（稳定在前、易变在后），同层按注册顺序。
本次触发（直接对话/观察描述/内心目标）永远追加在最尾部。这样历史之前的
前缀逐字节稳定，每轮只有尾部变化，前缀缓存命中最大化。

全局 contributor 来自装配方；档案级 contributor 挂在 profile 上，实现
"这个角色额外知道什么"（职业知识、专长）而不用改核心。
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from conversation.role.protocols import ContextRolePort
from conversation.role.context.trigger import render_trigger
from conversation.role.types import ContextContributor
from conversation.types import ContextBlock, Message


@dataclass
class ContextBuild:
    """上下文组装结果：交给 LLM 的消息序列 + 观测用块明细。"""

    messages: list[Message]
    blocks: list[ContextBlock]


class ContextBuilder:
    """按策略收集并排序上下文来源，产出一次请求的消息与块明细。"""

    def __init__(self) -> None:
        """创建空的全局来源列表；角色级来源从 profile 读取。"""
        self._contributors: list[ContextContributor] = []

    def register(self, contributor: ContextContributor) -> Callable[[], None]:
        """注册全局来源，返回撤销函数。"""
        self._contributors.append(contributor)

        def remove() -> None:
            """从列表中移除该来源。"""
            if contributor in self._contributors:
                self._contributors.remove(contributor)

        return remove

    def build(
        self,
        role: ContextRolePort,
        intent_kind: str,
        trigger: dict[str, Any],
        game_view: dict[str, Any] | None,
    ) -> ContextBuild:
        """组装当前回合的完整上下文。"""
        policy = role.profile.context
        contributors = list(self._contributors) + list(role.profile.contributors)
        if policy.allowed_sources is not None:
            allowed = set(policy.allowed_sources)
            contributors = [c for c in contributors if c.source in allowed]

        blocks: list[ContextBlock] = []
        # sorted 是稳定排序：同层级保持注册顺序
        for contributor in sorted(contributors, key=lambda c: c.tier):
            messages = contributor.render(
                role, intent_kind, trigger, game_view
            )
            if messages:
                blocks.append(
                    ContextBlock(contributor.source, contributor.tier, tuple(messages))
                )

        trigger = render_trigger(intent_kind, trigger)
        if policy.max_prompt_chars is not None:
            total = sum(b.char_count for b in blocks) + sum(
                len(m.content) for m in trigger
            )
            # 从最易变的尾部整块裁剪，保住稳定前缀；至少留一个块。
            # 触发消息永远保留，极端情况下总长度可能超过上限。
            while total > policy.max_prompt_chars and len(blocks) > 1:
                removed = blocks.pop()
                total -= removed.char_count

        messages = [m for block in blocks for m in block.messages]
        messages.extend(trigger)  # 本次触发永远在尾部
        return ContextBuild(messages=messages, blocks=blocks)
