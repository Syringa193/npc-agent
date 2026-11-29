"""上下文中心：收集来源、稳定排序，并提供可选压缩调用相位。

builder 只拥有固定流程与不变量校验，不实现 token、轮次或摘要策略。未注入
compactor 时保持原始构建结果；每个 contributor 收到独立的 trigger/game_view
副本，不能借开放字典修改其他来源或路由上下文。具体策略放在 context/compaction/。
"""

from __future__ import annotations

import copy
import inspect
from collections.abc import Callable
from typing import Any

from conversation.role.protocols import Compactor, ContextContributor, ContextRolePort
from conversation.role.types import ContextBlock, ContextBuild, GameView

from .compaction.types import CompactionRequest, validate_compaction_result
from .trigger import render_trigger


class ContextBuilder:
    """按策略收集上下文来源，并在显式相位调用可选压缩能力。"""

    def __init__(self, compactor: Compactor | None = None) -> None:
        """创建来源列表，并可注入一个默认关闭的压缩策略。"""
        self._contributors: list[ContextContributor] = []
        self.compactor: Compactor | None = compactor

    def set_compactor(self, compactor: Compactor | None) -> None:
        """替换压缩策略；None 表示关闭。"""
        self.compactor = compactor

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
        trigger: dict[str, Any],
        game_view: GameView | None,
        message_role: str = "system",
    ) -> ContextBuild:
        """收集并排序来源，追加当前 trigger，不执行压缩策略。"""
        policy = role.context_policy
        contributors = list(self._contributors)
        if policy.allowed_sources is not None:
            allowed = set(policy.allowed_sources)
            contributors = [c for c in contributors if c.source in allowed]

        blocks = []
        for contributor in sorted(contributors, key=lambda c: c.tier):
            messages = contributor.render(
                role,
                copy.deepcopy(trigger),
                copy.deepcopy(game_view),
            )
            if messages:
                blocks.append(
                    ContextBlock(contributor.source, contributor.tier, tuple(messages))
                )

        trigger_messages = tuple(render_trigger(trigger, message_role))
        return ContextBuild(blocks, trigger=trigger_messages)

    async def compact(
        self,
        build: ContextBuild,
        *,
        role_id: str,
        turn_id: str,
        history_count: int,
        max_prompt_chars: int | None,
        options: dict[str, Any],
    ) -> ContextBuild:
        """在显式相位调用可选压缩策略，并统一校验结果。

        未注入 compactor 时原样返回；builder 不实现具体预算策略，只构造请求、
        等待同步/异步结果，再核对 trigger、尾部位置、预算与报告字数。
        """
        if self.compactor is None:
            return build
        request = CompactionRequest(
            role_id,
            turn_id,
            copy.deepcopy(build),
            history_count,
            max_prompt_chars,
            copy.deepcopy(options),
        )
        result = self.compactor(request)
        if inspect.isawaitable(result):
            result = await result
        validated = validate_compaction_result(
            request,
            result,
            max_prompt_chars=max_prompt_chars,
        )
        return copy.deepcopy(validated)


__all__ = ["ContextBuilder"]
