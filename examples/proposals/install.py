"""proposal 装配入口：创建并安装 ProposalPlugin，返回可关闭句柄。"""

from __future__ import annotations

from collections.abc import Iterable

from conversation.role.types import RoleWritePolicy

from .plugin import ProposalHost, ProposalPlugin
from .tool import ProposalTool


def install_proposals(
    host: ProposalHost,
    tools: Iterable[ProposalTool] | None = None,
    *,
    max_per_turn: int = 8,
    write_policy: RoleWritePolicy | None = None,
) -> ProposalPlugin:
    """创建 proposal 插件并立即安装；返回可关闭实例。"""
    return ProposalPlugin(
        host,
        tools,
        max_per_turn=max_per_turn,
        write_policy=write_policy,
    ).install()


__all__ = ["install_proposals"]
