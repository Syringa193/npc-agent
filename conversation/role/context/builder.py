"""上下文组装中心：取有序来源、渲染消息、追加临时块与压缩相位。

builder 只拥有固定流程与不变量校验；来源注册/排序在 sources.py，具体渲染在
render.py，触发处理在 trigger.py，压缩合同与策略在 compaction/。每个 contributor
收到独立的 trigger 副本，不能借开放字典修改其他来源或路由上下文。
"""

from __future__ import annotations

import copy
import logging
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from conversation.role.protocols import ContextContributor, ContextRolePort
from conversation.role.types import (
    AssembledContext,
    ContextBlock,
    StabilityTier,
    TrustLevel,
)

from .render import apply_trust

from .compaction import (
    CompactionRequest,
    CompactionStrategy,
    ContextCompactionError,
    compact_history,
)
from .compaction.strategy import (
    compact_characters,
    truncate_history_to_tokens,
)
from .sources import ContextSources
from .token_counter import HeuristicTokenCounter
from .trigger import TriggerHistoryView, render_trigger

log = logging.getLogger(__name__)


def _trust_level(contributor: ContextContributor) -> TrustLevel:
    """读取来源信任级别；未声明时用协议默认 SYSTEM，非法值按 UNTRUSTED。"""
    raw = getattr(contributor, "trust", TrustLevel.SYSTEM)
    if isinstance(raw, TrustLevel):
        return raw
    try:
        return TrustLevel(raw)
    except (TypeError, ValueError):
        return TrustLevel.UNTRUSTED


class ContextBuilder:
    """按策略收集上下文来源，并在显式相位调用可选压缩能力。"""

    def __init__(
        self,
        compactor: CompactionStrategy | None = None,
        token_counter=None,
    ) -> None:
        """创建来源管理器，并可注入压缩策略与 token 估算器。"""
        self._sources = ContextSources()
        self._compactor = compactor
        self._token_counter = token_counter or HeuristicTokenCounter()

    @property
    def token_counter(self):
        """当前 token 估算器；供回合指标读取。"""
        return self._token_counter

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
        所有 contributor 共享同一份 trigger 快照，必须按只读处理；尾部
        trigger 渲染仍使用调用方原始载荷。
        """
        if history_exclude_seq > 0:
            role = TriggerHistoryView(role, history_exclude_seq)

        trigger_snapshot = copy.deepcopy(trigger)
        blocks = []
        for contributor in self._sources.ordered(role.context_policy):
            trust = _trust_level(contributor)
            messages = contributor.render(role, trigger_snapshot)
            if messages:
                blocks.append(
                    ContextBlock(
                        contributor.source,
                        contributor.tier,
                        tuple(apply_trust(messages, trust)),
                        trust,
                    )
                )

        # 与已渲染来源同名的 trigger 键由该来源专属呈现（如 game_view），
        # 尾部不再重复 JSON 投影，避免双份内容且信任前缀不一致。
        consumed = {block.source for block in blocks}
        trigger_messages = tuple(
            render_trigger(trigger, message_role, consumed_keys=consumed)
        )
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
        if block.trust == TrustLevel.SYSTEM:
            prepared = copy.deepcopy(block)
        else:
            prepared = replace(
                copy.deepcopy(block),
                messages=tuple(
                    apply_trust(block.messages, block.trust)
                ),
            )
        blocks = list(build.blocks)
        index = len(blocks)
        for position, existing in enumerate(blocks):
            if existing.tier > block.tier:
                index = position
                break
        blocks.insert(index, prepared)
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
        max_prompt_tokens: int | None = None,
        compact_trigger: float = 0.82,
        compact_keep_recent: float = 0.15,
        options: dict[str, Any],
    ) -> AssembledContext:
        """按 token 或字符预算压缩历史；非历史层只校验、不删改。

        设置了 max_prompt_tokens 时优先用 token 预算：总估算超过
        trigger×预算才压缩，保留最近完整轮次且永远保留最新轮；没有 token
        预算时沿用字符策略，同样保底最新轮，压缩器失败时回退整轮截断。
        非历史部分超预算直接失败。
        """
        if max_prompt_tokens is not None:
            return await self._compact_tokens(
                build,
                max_prompt_tokens=max_prompt_tokens,
                compact_trigger=compact_trigger,
                compact_keep_recent=compact_keep_recent,
                options=options,
            )
        if self._compactor is None:
            return build
        history_block = self._single_history_block(build)
        if history_block is None or not history_block.messages:
            self._require_non_history_budget(build, max_prompt_chars)
            return build

        max_history_chars: int | None = None
        if max_prompt_chars is not None:
            max_history_chars = max_prompt_chars - self._non_history_chars(
                build, history_block
            )
            if max_history_chars < 0:
                raise ContextCompactionError(
                    "非历史上下文已超过 prompt 预算，压缩不能删改它们"
                )

        request = CompactionRequest(
            history=tuple(history_block.messages),
            max_chars=max_history_chars,
            options=copy.deepcopy(options),
        )
        kept = None
        try:
            kept = await compact_history(request, self._compactor)
        except Exception:
            log.warning(
                "上下文压缩失败，回退整轮截断", exc_info=True
            )
        if kept is None:
            # 保底与 token 路径一致：保留最新轮，超预算交给能力裁剪兜底。
            kept = compact_characters(request)
        if kept == history_block.messages:
            return build
        return self._with_history(build, history_block, kept)

    async def _compact_tokens(
        self,
        build: AssembledContext,
        *,
        max_prompt_tokens: int,
        compact_trigger: float,
        compact_keep_recent: float,
        options: dict[str, Any],
    ) -> AssembledContext:
        """按 token 预算压缩历史；自定义压缩器可先产出摘要，超预算再回退截断。"""
        history_block = self._single_history_block(build, non_empty=True)
        non_history_tokens = self._non_history_tokens(build, history_block)
        if non_history_tokens > max_prompt_tokens:
            raise ContextCompactionError(
                "非历史上下文已超过 token 预算，压缩不能删改它们"
            )
        if history_block is None:
            return build
        history_tokens = self._token_counter.estimate_messages(
            history_block.messages
        )
        threshold = int(max_prompt_tokens * compact_trigger)
        if non_history_tokens + history_tokens <= threshold:
            return build
        budget = max(0, threshold - non_history_tokens)
        kept = None
        if self._compactor is not None:
            request = CompactionRequest(
                history=history_block.messages,
                max_chars=None,
                max_tokens=budget,
                token_counter=self._token_counter,
                options={
                    **copy.deepcopy(options),
                    "keep_recent_ratio": compact_keep_recent,
                },
            )
            try:
                candidate = await compact_history(request, self._compactor)
                if (
                    self._token_counter.estimate_messages(candidate)
                    <= budget
                ):
                    kept = candidate
            except Exception:
                log.warning(
                    "上下文压缩失败，回退整轮截断", exc_info=True
                )
                kept = None
        if kept is None:
            kept = truncate_history_to_tokens(
                history_block.messages, budget, self._token_counter
            )
        if kept == history_block.messages:
            return build
        return self._with_history(build, history_block, kept)

    @staticmethod
    def _single_history_block(
        build: AssembledContext, *, non_empty: bool = False
    ) -> ContextBlock | None:
        """返回唯一的 APPEND_ONLY 历史块；多于一个直接失败。"""
        blocks = [
            block
            for block in build.blocks
            if block.tier == StabilityTier.APPEND_ONLY
            and (block.messages or not non_empty)
        ]
        if len(blocks) > 1:
            raise ContextCompactionError(
                "上下文中只能有一个 APPEND_ONLY 历史块"
            )
        return blocks[0] if blocks else None

    @staticmethod
    def _non_history_chars(
        build: AssembledContext, history_block: ContextBlock | None
    ) -> int:
        """统计非历史层与 trigger 的字符数。"""
        return sum(
            len(message.content)
            for block in build.blocks
            if block is not history_block
            for message in block.messages
        ) + sum(len(message.content) for message in build.trigger)

    def _non_history_tokens(
        self, build: AssembledContext, history_block: ContextBlock | None
    ) -> int:
        """统计非历史层与 trigger 的 token 数。"""
        return sum(
            self._token_counter.estimate_messages(block.messages)
            for block in build.blocks
            if block is not history_block
        ) + self._token_counter.estimate_messages(build.trigger)

    @staticmethod
    def _with_history(
        build: AssembledContext,
        history_block: ContextBlock,
        kept: tuple,
    ) -> AssembledContext:
        """返回替换历史块后的新构建结果；空历史块直接移除。"""
        blocks = []
        for block in build.blocks:
            if block is history_block:
                if kept:
                    blocks.append(replace(block, messages=kept))
            else:
                blocks.append(block)
        return copy.deepcopy(
            AssembledContext(blocks, trigger=build.trigger)
        )

    def _require_non_history_budget(
        self, build: AssembledContext, max_prompt_chars: int | None
    ) -> None:
        """没有可压缩历史时，非历史层本身也不能超过预算。"""
        if max_prompt_chars is None:
            return
        if self._non_history_chars(build, None) > max_prompt_chars:
            raise ContextCompactionError(
                "非历史上下文已超过 prompt 预算，压缩不能删改它们"
            )


__all__ = ["ContextBuilder"]
