"""上下文组装中心：取有序来源、渲染消息、追加临时块与压缩相位。

builder 只拥有固定流程与不变量校验；来源注册/排序在 sources.py，具体渲染在
render.py，触发处理在 trigger.py，压缩合同与策略在 compaction/。每个 contributor
收到独立的 trigger 副本，不能借开放字典修改其他来源或路由上下文。
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from conversation.role.protocols import ContextContributor, ContextRolePort
from conversation.role.types import AssembledContext, ContextBlock, StabilityTier

from .compaction import (
    CompactionRequest,
    CompactionStrategy,
    ContextCompactionError,
    compact_history,
)
from .sources import ContextSources
from .trigger import TriggerHistoryView, render_trigger


class ContextBuilder:
    """按策略收集上下文来源，并在显式相位调用可选压缩能力。"""

    def __init__(self, compactor: CompactionStrategy | None = None) -> None:
        """创建来源管理器，并可注入一个默认关闭的压缩策略。"""
        self._sources = ContextSources()
        self._compactor = compactor

    def register(self, contributor: ContextContributor) -> Callable[[], None]:
        """注册长期来源；这是具体实现的装配入口，不属于 ContextProtocol。"""
        return self._sources.register(contributor)

    def build(
        self,
        role: ContextRolePort,
        trigger: dict[str, Any],
        message_role: str = "system",
        *,
        history_exclude_seq: int = 0,
    ) -> AssembledContext:
        """收集并排序来源，追加当前 trigger，不执行压缩策略。

        排序只发生在同一稳定性层级内：策略的 source_order 优先，其次来源
        显式 order；未声明 order 的来源排在该层最后，最后按注册顺序稳定。
        """
        if history_exclude_seq > 0:
            role = TriggerHistoryView(role, history_exclude_seq)

        blocks = []
        for contributor in self._sources.ordered(role.context_policy):
            messages = contributor.render(role, copy.deepcopy(trigger))
            if messages:
                blocks.append(
                    ContextBlock(contributor.source, contributor.tier, tuple(messages))
                )

        trigger_messages = tuple(render_trigger(trigger, message_role))
        return AssembledContext(blocks, trigger=trigger_messages)

    def add_block(
        self, build: AssembledContext, block: ContextBlock
    ) -> AssembledContext:
        """返回追加临时块后的新构建结果；不修改 Context 或输入 build。

        临时块只作用于本次构建，默认放在同层末尾。APPEND_ONLY 是历史投影，
        不允许通过临时块复制第二份；长期来源应由开发者注册到 Context 内部。
        """
        if block.tier == StabilityTier.APPEND_ONLY:
            raise ValueError("临时上下文块不能使用 APPEND_ONLY 层")
        blocks = list(build.blocks)
        index = len(blocks)
        for position, existing in enumerate(blocks):
            if existing.tier > block.tier:
                index = position
                break
        blocks.insert(index, copy.deepcopy(block))
        return copy.deepcopy(
            AssembledContext(
                blocks,
                trigger=build.trigger,
            )
        )

    async def compact(
        self,
        build: AssembledContext,
        *,
        max_prompt_chars: int | None,
        options: dict[str, Any],
    ) -> AssembledContext:
        """只把 APPEND_ONLY 历史交给压缩策略，并统一校验结果。

        未注入 compactor 时原样返回。预算减去其它四层与 trigger 后得到历史预算；
        如果非历史部分已超预算，直接失败，压缩插件无权删改它们。
        """
        if self._compactor is None:
            return build
        history_blocks = [
            block
            for block in build.blocks
            if block.tier == StabilityTier.APPEND_ONLY
        ]
        if not history_blocks:
            self._require_non_history_budget(build, max_prompt_chars)
            return build
        if len(history_blocks) > 1:
            raise ContextCompactionError(
                "上下文中只能有一个 APPEND_ONLY 历史块"
            )
        history_block = history_blocks[0]
        if not history_block.messages:
            self._require_non_history_budget(build, max_prompt_chars)
            return build

        max_history_chars: int | None = None
        if max_prompt_chars is not None:
            non_history_chars = sum(
                len(message.content)
                for block in build.blocks
                if block is not history_block
                for message in block.messages
            ) + sum(len(message.content) for message in build.trigger)
            max_history_chars = max_prompt_chars - non_history_chars
            if max_history_chars < 0:
                raise ContextCompactionError(
                    "非历史上下文已超过 prompt 预算，压缩不能删改它们"
                )

        request = CompactionRequest(
            history=tuple(history_block.messages),
            max_chars=max_history_chars,
            options=copy.deepcopy(options),
        )
        validated = await compact_history(request, self._compactor)
        blocks = []
        for block in build.blocks:
            if block is history_block:
                if validated:
                    blocks.append(replace(block, messages=validated))
            else:
                blocks.append(block)
        return copy.deepcopy(
            AssembledContext(
                blocks,
                trigger=build.trigger,
            )
        )

    @staticmethod
    def _require_non_history_budget(
        build: AssembledContext, max_prompt_chars: int | None
    ) -> None:
        """没有可压缩历史时，非历史层本身也不能超过预算。"""
        if max_prompt_chars is None:
            return
        total = sum(
            len(message.content)
            for block in build.blocks
            for message in block.messages
        ) + sum(len(message.content) for message in build.trigger)
        if total > max_prompt_chars:
            raise ContextCompactionError(
                "非历史上下文已超过 prompt 预算，压缩不能删改它们"
            )


__all__ = ["ContextBuilder"]
