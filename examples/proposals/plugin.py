"""proposal 插件门面：只读工具收集提议，after_parse 合并到最终响应。

真正写入仍由 ResultRouter、PrecommitChain 与 Role.apply_patch 完成；插件不
直接修改角色、历史或游戏状态。默认 ResultRouter 会把 role_updates 转成
RolePatch；自定义 router 必须保留该字段，否则提议不会被提交。
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any, Protocol

from conversation.role.types import (
    ParsedResponse,
    RoleHookContext,
    RoleWritePolicy,
    TurnStarted,
)

from .buffer import ProposalBuffer
from .tool import ProposalTool, make_role_update_tool

log = logging.getLogger(__name__)

# 提议来自模型工具：默认只允许卡 data 与非受保护配置，不能借 plugin writer
# 写入 persona/secrets/context/tool/plugin。
DEFAULT_PROPOSAL_WRITE_POLICY = RoleWritePolicy(
    model=frozenset({"card.data", "configs"})
)


class ProposalHost(Protocol):
    """proposal 装配所需的最小宿主面。"""

    def make_api(self) -> Any:
        """创建表层插件 API。"""
        ...

    def make_role_hooks_api(self) -> Any:
        """创建角色钩子 API。"""
        ...


class ProposalPlugin:
    """按回合收集 proposal tools 的提议，并在最终响应中交给提交门。"""

    def __init__(
        self,
        host: ProposalHost,
        tools: Iterable[ProposalTool] | None = None,
        *,
        max_per_turn: int = 8,
        write_policy: RoleWritePolicy | None = None,
    ) -> None:
        """创建缓冲与工具表，但尚未注册到宿主。"""
        self._buffer = ProposalBuffer(max_per_turn)
        self._tools = tuple(
            tools if tools is not None else (make_role_update_tool(),)
        )
        self._write_policy = write_policy or DEFAULT_PROPOSAL_WRITE_POLICY
        self._api = host.make_api()
        self._hooks = host.make_role_hooks_api()
        self._installed = False

    @property
    def buffer(self) -> ProposalBuffer:
        """返回回合提议缓冲，供宿主观测或测试。"""
        return self._buffer

    @property
    def installed(self) -> bool:
        """返回插件是否已注册且未关闭。"""
        return self._installed

    def install(self) -> "ProposalPlugin":
        """注册全部工具、最终响应钩子与回合清理。"""
        if self._installed:
            return self
        try:
            for tool in self._tools:
                tool.install(self._api, self._buffer)
            self._hooks.on_after_parse(self._after_parse)
            self._api.on_event(TurnStarted, self._on_turn_started)
        except Exception:
            self.close()
            raise
        self._installed = True
        return self

    def close(self) -> None:
        """撤销工具、钩子与待提交提议；可重复调用。"""
        self._hooks.close()
        self._api.close()
        self._buffer.clear()
        self._installed = False

    def _after_parse(
        self, context: RoleHookContext, response: ParsedResponse
    ) -> ParsedResponse:
        """最终响应没有工具调用时，把 pending 提议并入 role_updates。"""
        if response.tool_calls:
            return response
        patches = self._buffer.consume(context.role_id)
        if not patches:
            return response
        updates = [
            update for patch in patches for update in patch.updates
        ]
        accepted, rejected = self._write_policy.filter_model_updates(updates)
        if rejected:
            log.warning(
                "提议更新被写入策略拒绝（role=%s）: %s",
                context.role_id,
                ", ".join(rejected),
            )
        response.role_updates = accepted + list(response.role_updates)
        return response

    def _on_turn_started(self, event: TurnStarted) -> None:
        """新回合丢弃上一回合未提交的提议。"""
        self._buffer.clear(event.role_id)


__all__ = ["ProposalHost", "ProposalPlugin"]
