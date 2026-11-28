"""角色运行期服务：可替换能力的组合与回合执行协调。

RoleServices 是 Role 与具体实现之间的唯一适配层：context/compaction、
provider、store、hooks、events、schema 来源、工具、parser/router 与
role updates 都由这里持有并适配；记忆策略由装配期 contributor 安装，
不在这里保存。Role 只调用稳定方法，不感知实现类型。

服务不保存角色状态：history、seq、card 与派生策略仍只属于 Role。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from conversation.role.agent.response_parse import DefaultResponseParse
from conversation.role.agent.result_router import DefaultResultRouter
from conversation.role.agent.role_agent import RoleAgent
from conversation.role.protocols import (
    AgentTurnHost,
    ContextPipeline,
    EventSink,
    GameViewProvider,
    LLMProvider,
    ResponseParse,
    ResultRouter,
    RoleHooksPort,
    RoleStore,
    SchemaSource,
    ToolGateway,
    ToolSchemaProvider,
)
from conversation.role.types import (
    AgentTurnOutcome,
    RoleUpdateRegistry,
    TurnToken,
    default_role_update_registry,
)

if TYPE_CHECKING:
    from conversation.role.role import Role
    from conversation.role.types import HistoryEntry, RoleUpdate


class RoleServices:
    """单角色能力组合器；持有可替换实现并暴露稳定执行/适配方法。"""

    def __init__(
        self,
        *,
        context: ContextPipeline,
        provider: LLMProvider,
        store: RoleStore,
        hooks: RoleHooksPort,
        events: EventSink,
        game_view_provider: GameViewProvider,
        effects: SchemaSource,
        actions: SchemaSource,
        tool_gateway: ToolGateway | None = None,
        tool_schema_provider: ToolSchemaProvider | None = None,
        llm_timeout_seconds: float | None = 20.0,
        response_parse: ResponseParse | None = None,
        result_router: ResultRouter | None = None,
        role_updates: RoleUpdateRegistry | None = None,
    ) -> None:
        """保存共享能力与默认实现；服务之间不互相持有状态。"""
        self._context = context
        self._provider = provider
        self._store = store
        self._hooks = hooks
        self._events = events
        self._game_view_provider = game_view_provider
        self._effects = effects
        self._actions = actions
        self._tool_gateway = tool_gateway
        self._tool_schema_provider = tool_schema_provider
        self._llm_timeout_seconds = llm_timeout_seconds
        self._response_parse = response_parse or DefaultResponseParse()
        self._result_router = result_router or DefaultResultRouter()
        self._role_updates = role_updates or default_role_update_registry()
        self._agent: RoleAgent | None = None

    async def execute_turn(
        self,
        role: "Role",
        intent_kind: str,
        trigger: dict,
        token: TurnToken,
        role_runtime: AgentTurnHost,
    ) -> AgentTurnOutcome:
        """通过惰性装配的 RoleAgent 执行一个回合。"""
        return await self._agent_instance().run(
            role, intent_kind, trigger, token, role_runtime
        )

    def _agent_instance(self) -> RoleAgent:
        """返回本角色复用的 RoleAgent，并完成首次依赖装配。"""
        if self._agent is None:
            self._agent = RoleAgent(
                context_builder=self._context,
                llm_provider=self._provider,
                role_hooks=self._hooks,
                events=self._events,
                game_view_provider=self._game_view_provider,
                tool_gateway=self._tool_gateway,
                tool_schema_provider=self._tool_schema_provider,
                llm_timeout_seconds=self._llm_timeout_seconds,
                response_parse=self._response_parse,
                result_router=self._result_router,
            )
        return self._agent

    def response_schema(self, role: "Role") -> dict:
        """按当前 parser、动作/效果 schema 与工具白名单组装输出协议。"""
        parser = self._hooks.response_parse(self._response_parse)
        tools = []
        if self._tool_schema_provider is not None:
            tools = self._tool_schema_provider.schemas(
                role.tool_policy.allowed
            ) or []
        return parser.schema(
            self._actions.schemas(),
            self._effects.schemas(),
            tools,
        )

    def apply_updates(
        self, role: "Role", updates: tuple["RoleUpdate", ...]
    ) -> None:
        """把声明式角色更新交给当前注册表分发。"""
        self._role_updates.apply_all(role, updates)

    def save_history(
        self, role_id: str, history: Sequence["HistoryEntry"]
    ) -> None:
        """把角色历史快照写入当前存档实现。"""
        self._store.save(role_id, history)
