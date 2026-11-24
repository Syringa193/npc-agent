"""角色域服务组合：由 Role 持有，服务之间互不交流。

context/provider/store/hooks/events/effects/actions 都必须由装配方注入；
Role 只在完全没有服务（纯数据测试）时使用空注册表兜底，不制造静默替身。
"""

from __future__ import annotations

from dataclasses import dataclass

from conversation.actions import ActionRegistry
from conversation.events import EventStream
from conversation.role.context.builder import ContextBuilder
from conversation.role.hooks import RoleHooks
from conversation.role.protocols import RoleViewProvider
from conversation.role.provider.base import LLMProvider
from conversation.role.store.contracts import RoleStore
from conversation.types import EffectRegistry, ToolGateway, ToolSchemaProvider


@dataclass
class RoleServices:
    """角色运行时依赖的一组里层服务；由装配方注入，服务之间互不交流。"""

    context: ContextBuilder
    provider: LLMProvider
    store: RoleStore
    hooks: RoleHooks
    events: EventStream
    role_view_provider: RoleViewProvider
    effects: EffectRegistry
    actions: ActionRegistry
    tool_gateway: ToolGateway | None = None
    tool_schema_provider: ToolSchemaProvider | None = None
    llm_timeout_seconds: float | None = 20.0
