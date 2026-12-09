"""技能插件门面：组合目录、运行时、索引/正文来源、工具与工具闸门。

技能不进入核心；宿主通过 make_api、make_role_hooks_api 与
register_context_source 三个现有接缝装配。关闭时按注册逆序撤销全部资源。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any, Protocol

from conversation.role.protocols import ContextContributor
from conversation.role.types import (
    RoleHookContext,
    ToolCallContext,
    TrustLevel,
    TurnStarted,
)

from .catalog import SkillCatalog
from .contributors import SkillBodyContributor, SkillIndexContributor
from .runtime import READ_SKILL_TOOL, SkillRuntime
from .tool import ReadSkillTool


class SkillHost(Protocol):
    """技能装配所需的最小宿主面；Pipeline 与 GameSession 都满足。"""

    def make_api(self) -> Any:
        """创建表层插件 API。"""
        ...

    def make_role_hooks_api(self) -> Any:
        """创建角色钩子 API。"""
        ...

    def register_context_source(
        self, contributor: ContextContributor
    ) -> Callable[[], None]:
        """注册长期上下文来源并返回撤销函数。"""
        ...


class SkillPlugin:
    """一个可安装、可关闭的技能能力包。"""

    def __init__(
        self,
        host: SkillHost,
        roots: Iterable[str | Path],
        *,
        roles: Mapping[str, Iterable[str] | None] | None = None,
        trust: TrustLevel = TrustLevel.SYSTEM,
        max_active: int = 4,
        max_body_bytes: int = 128 * 1024,
        max_context_chars: int = 24000,
        include_path: bool = True,
    ) -> None:
        """创建目录与运行时，但尚未注册到宿主。"""
        self._host = host
        self._catalog = SkillCatalog(roots, max_body_bytes=max_body_bytes)
        self._runtime = SkillRuntime(
            self._catalog, roles=roles, max_active=max_active
        )
        self._tool = ReadSkillTool(self._runtime)
        self._trust = trust
        self._max_context_chars = max_context_chars
        self._include_path = include_path
        self._api = host.make_api()
        self._hooks = host.make_role_hooks_api()
        self._index_unsub: Callable[[], None] | None = None
        self._body_unsub: Callable[[], None] | None = None
        self._installed = False

    @property
    def catalog(self) -> SkillCatalog:
        """返回技能目录，供宿主检查或测试。"""
        return self._catalog

    @property
    def runtime(self) -> SkillRuntime:
        """返回技能运行时，供宿主显式激活禁用技能。"""
        return self._runtime

    @property
    def installed(self) -> bool:
        """返回插件是否已注册且未关闭。"""
        return self._installed

    def install(self) -> "SkillPlugin":
        """注册索引、正文、工具与钩子；重复调用无副作用。"""
        if self._installed:
            return self
        try:
            self._index_unsub = self._host.register_context_source(
                SkillIndexContributor(
                    self._runtime,
                    trust=self._trust,
                    include_path=self._include_path,
                )
            )
            self._body_unsub = self._host.register_context_source(
                SkillBodyContributor(
                    self._runtime,
                    trust=self._trust,
                    max_chars=self._max_context_chars,
                    include_path=self._include_path,
                )
            )
            self._hooks.on_before_tool_call(self._gate)
            self._api.on_event(TurnStarted, self._on_turn_started)
            self._tool.install(self._api)
        except Exception:
            self.close()
            raise
        self._installed = True
        return self

    def activate(self, role_id: str, name: str) -> Any:
        """宿主显式激活技能，包括 disable-model-invocation 的技能。"""
        return self._runtime.activate(role_id, name, explicit=True)

    def close(self) -> None:
        """撤销来源、钩子、工具与激活状态；可重复调用。"""
        if self._index_unsub is not None:
            self._index_unsub()
            self._index_unsub = None
        if self._body_unsub is not None:
            self._body_unsub()
            self._body_unsub = None
        self._hooks.close()
        self._api.close()
        self._runtime.clear()
        self._installed = False

    def _gate(
        self, context: RoleHookContext, call_context: ToolCallContext
    ) -> bool:
        """技能声明 allowed-tools 后，只放行其并集与 read_skill。"""
        allowed = self._runtime.allowed_tools(context.role_id)
        if allowed is None:
            return True
        if call_context.call.name == READ_SKILL_TOOL:
            return True
        return call_context.call.name in allowed

    def _on_turn_started(self, event: TurnStarted) -> None:
        """新回合清空该角色的技能激活状态。"""
        self._runtime.begin_turn(event.role_id)


__all__ = ["SkillHost", "SkillPlugin"]
