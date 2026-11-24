"""角色：里层门面与持久状态。

Role 负责“我是谁、我知道什么、我说过什么”，并通过 RoleServices 管理
context、provider、store、agent、effects、hooks：
- 角色卡/档案（静态内容与行为策略）；
- 历史（两类条目：dialogue 对话、observation 感知观察）；
- 回合执行入口 run_turn、提交 commit_turn、持久化 save。

信息与工作分离：感知到达即由 RoleRuntime 调 record_observation 写入历史；
是否开工是另一个决定。取消回合不会丢信息，因为信息住在历史里。
记忆/信念/关系/心情等不内置：由 hooks/contributor 扩展。
"""

import copy

from conversation.role.protocols import AgentTurnHost
from conversation.role.agent import RoleAgent
from conversation.role.profile import RoleProfile
from conversation.role.services import RoleServices
from conversation.role.types import AgentTurnOutcome, RoleView
from conversation.actions import ActionRegistry, default_action_registry
from conversation.types import (
    EffectRegistry,
    HistoryEntry,
    RoleResponse,
    TurnToken,
    default_effect_registry,
)


class Role:
    """角色门面：持有静态档案与历史，并编排一次回合的执行。"""

    def __init__(
        self,
        profile: RoleProfile,
        history: list[HistoryEntry] | None = None,
        services: RoleServices | None = None,
    ) -> None:
        """用档案、已有历史与服务组装角色。"""
        self.profile = profile
        self.card = profile.card
        self.history: list[HistoryEntry] = list(history or [])
        self.services = services
        self.effects: EffectRegistry = (
            services.effects if services is not None else default_effect_registry()
        )
        self.actions: ActionRegistry = (
            services.actions if services is not None else default_action_registry()
        )
        self._agent: RoleAgent | None = None

    @property
    def id(self) -> str:
        """角色唯一标识。"""
        return self.card.id

    @property
    def name(self) -> str:
        """角色展示名。"""
        return self.card.name

    @property
    def turn_count(self) -> int:
        """已提交的 dialogue 条目数（观察条目不计入）。"""
        return sum(1 for entry in self.history if entry.kind == "dialogue")

    @property
    def action_registry(self) -> ActionRegistry:
        """当前动作注册表。"""
        return self.actions

    def attach_services(self, services: RoleServices) -> None:
        """由角色工厂注入里层服务；服务之间不互相持有。"""
        self.services = services
        self.effects = services.effects
        self.actions = services.actions
        self._agent = None

    async def run_turn(
        self,
        intent_kind: str,
        trigger: dict,
        token: TurnToken,
        role_runtime: AgentTurnHost,
    ) -> AgentTurnOutcome:
        """执行一个回合；具体上下文、模型与工具流程由 RoleAgent 负责。"""
        return await self._get_agent().run(
            self, intent_kind, trigger, token, role_runtime
        )

    def _get_agent(self) -> RoleAgent:
        """惰性创建并复用该角色的 RoleAgent。"""
        if self.services is None:
            raise RuntimeError(f"角色 {self.id} 未配置 RoleServices")
        if self._agent is None:
            self._agent = RoleAgent(
                context_builder=self.services.context,
                llm_provider=self.services.provider,
                role_hooks=self.services.hooks,
                events=self.services.events,
                role_view_provider=self.services.role_view_provider,
                tool_gateway=self.services.tool_gateway,
                tool_schema_provider=self.services.tool_schema_provider,
                llm_timeout_seconds=self.services.llm_timeout_seconds,
            )
        return self._agent

    def record_observation(self, entry: HistoryEntry) -> None:
        """把一条中立观察写入历史（不开回合也会记录）。"""
        self.history.append(entry)
        self.save()

    def commit_turn(self, intent_kind: str, response: RoleResponse) -> None:
        """提交点写入历史：只追加已说出的台词（观察已在感知时记录）。"""
        if response.say:
            self.history.append(
                HistoryEntry(
                    "dialogue",
                    {"say": response.say},
                    source_id=self.id,
                )
            )

    def append_exchange(self, user_text: str, role_text: str | None) -> None:
        """直接追加一问一答；主要用于导入外部历史或测试。"""
        self.history.append(HistoryEntry("observation", {"text": user_text}))
        if role_text:
            self.history.append(
                HistoryEntry(
                    "dialogue",
                    {"say": role_text},
                    source_id=self.id,
                )
            )

    def append_entry(self, entry: HistoryEntry) -> None:
        """追加一条中立历史条目；供效果处理器等 role 域内写入方使用。"""
        self.history.append(entry)

    def trim_history(self, keep_recent: int) -> int:
        """裁掉旧历史，只留最近 keep_recent 条；返回裁剪条数。

        摘要/压缩等长期记忆策略不内置，由开发者用 hooks 实现。
        """
        keep_recent = max(0, keep_recent)
        trimmed = max(0, len(self.history) - keep_recent)
        if trimmed:
            self.history = self.history[-keep_recent:] if keep_recent else []
        return trimmed

    def history_snapshot(self, limit: int | None = None) -> tuple[HistoryEntry, ...]:
        """只读历史查询；不把可变的 history 容器交给外部。"""
        if limit is None:
            return tuple(self.history)
        if limit <= 0:
            return ()
        return tuple(self.history[-limit:])

    def view(self) -> RoleView:
        """跨层只读快照；节点状态与队列在表层，不混进角色视图。"""
        return RoleView(
            card=copy.deepcopy(self.card),
            turn_count=self.turn_count,
        )

    def update_card(self, updates: dict) -> tuple[str, ...]:
        """按角色域白名单更新卡片；合并与策略刷新由 RoleProfile 负责。"""
        applied = self.profile.update_card(updates)
        if applied:
            self.card = self.profile.card
        return applied

    def save(self) -> None:
        """把当前历史写入角色存档；未注入 store 时不做任何事。"""
        if self.services is None:
            return
        self.services.store.save(self.id, self.history)
