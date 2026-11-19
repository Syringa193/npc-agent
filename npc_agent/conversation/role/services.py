"""角色域服务组合：由 Role 持有，服务之间互不交流。

context/provider/store/agent_loop/hooks 只被 Role 编排；Role 是里层门面，
RoleAgent 只是它内部的回合引擎。
"""

from __future__ import annotations

from dataclasses import dataclass

from npc_agent.conversation.protocols import RoleViewProvider
from npc_agent.conversation.role.context.builder import ContextBuilder
from npc_agent.conversation.role.effect_registry import EffectRegistry, default_effect_registry
from npc_agent.conversation.role.hooks import RoleHooks
from npc_agent.conversation.role.provider.base import LLMProvider
from npc_agent.conversation.role.store.contracts import RoleStore
from npc_agent.shared.actions import ActionRegistry, default_action_registry
from npc_agent.shared.events import EventStream
from npc_agent.shared.tool_contracts import ToolGateway

@dataclass
class RoleServices:
    context: ContextBuilder
    provider: LLMProvider
    store: RoleStore
    hooks: RoleHooks
    events: EventStream
    role_view_provider: RoleViewProvider
    effects: EffectRegistry | None = None
    actions: ActionRegistry | None = None
    tool_gateway: ToolGateway | None = None
    llm_timeout_seconds: float | None = 20.0

    def effect_registry(self) -> EffectRegistry:
        # 共享注册表由装配方注入；单独构造服务时退回内置集合。
        if self.effects is None:
            self.effects = default_effect_registry()
        return self.effects

    def action_registry(self) -> ActionRegistry:
        if self.actions is None:
            self.actions = default_action_registry()
        return self.actions
