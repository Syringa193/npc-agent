"""角色：里层门面与持久状态。

Role 负责“我是谁、我说过什么”，并通过 RoleServices 管理 context、provider、
store、agent_loop、effects、hooks：
- 角色卡/档案（静态内容与行为策略）；
- 对话历史（只追加）；
- 启动模式与最近活跃时间；
- 回合执行入口 run_turn、持久化 save、效果应用 apply_effect。

记忆/信念/关系/心情等不内置：角色“知道什么”由游戏经 get_role_view 或自定义
contributor 提供，长期记忆由开发者用 hooks/contributor 扩展。一次运行中的
激活状态、inbox、回合阶段/令牌/取消标志都在 runtime 的 RoleRuntime；请求队列
在 scheduler。Role 不持有这些表层运行时对象。
"""

import time
from dataclasses import fields, replace
from typing import Callable

from npc_agent.conversation.role.agent import RoleAgent, RoleTurnOutcome
from npc_agent.conversation.role.effect_registry import (
    EffectRegistry,
    default_effect_registry,
)
from npc_agent.conversation.role.policies import ContextPolicy, ToolPolicy
from npc_agent.conversation.role.profile import RoleProfile
from npc_agent.conversation.role.services import RoleServices
from npc_agent.conversation.protocols import TurnHost
from npc_agent.conversation.role.view import RoleView
from npc_agent.shared.actions import ActionRegistry, default_action_registry
from npc_agent.shared.internal_effect import InternalEffect
from npc_agent.shared.intent import REPLY, TurnIntent
from npc_agent.shared.llm_messages import Message
from npc_agent.shared.response import RoleResponse
from npc_agent.shared.start_mode import StartMode
from npc_agent.shared.turn import TurnToken


class Role:
    def __init__(
        self,
        profile: RoleProfile,
        history: list[Message] | None = None,
        services: RoleServices | None = None,
    ) -> None:
        self.profile = profile
        self.card = profile.card
        self.history: list[Message] = list(history or [])
        self.services = services
        self.effects: EffectRegistry = (
            services.effect_registry() if services is not None
            else default_effect_registry()
        )
        self.actions: ActionRegistry = (
            services.action_registry() if services is not None
            else default_action_registry()
        )
        self._engine: RoleAgent | None = None
        self.start_mode = profile.start_mode
        self.last_active_at: float | None = None

    @property
    def id(self) -> str:
        return self.card.id

    @property
    def name(self) -> str:
        return self.card.name

    @property
    def turn_count(self) -> int:
        """直接对话回合数（环境反应不计入）。"""
        return sum(1 for m in self.history if m.role == "user")

    def attach_services(self, services: RoleServices) -> None:
        """由角色工厂注入里层服务；服务之间不互相持有。"""
        self.services = services
        self.effects = services.effect_registry()
        self.actions = services.action_registry()
        self._engine = None

    @property
    def effect_kinds(self) -> tuple[str, ...]:
        return self.effects.kinds()

    @property
    def action_registry(self) -> ActionRegistry:
        return self.actions

    def _turn_engine(self) -> RoleAgent:
        if self.services is None:
            raise RuntimeError(f"角色 {self.id} 未配置 RoleServices")
        if self._engine is None:
            self._engine = RoleAgent(
                context_builder=self.services.context,
                llm_provider=self.services.provider,
                role_hooks=self.services.hooks,
                events=self.services.events,
                role_view_provider=self.services.role_view_provider,
                tool_gateway=self.services.tool_gateway,
                llm_timeout_seconds=self.services.llm_timeout_seconds,
            )
        return self._engine

    async def run_turn(
        self,
        intent: TurnIntent,
        token: TurnToken,
        role_runtime: TurnHost,
        *,
        on_admitted: Callable[[], None] | None = None,
    ) -> RoleTurnOutcome:
        return await self._turn_engine().run(
            self, intent, token, role_runtime, on_admitted=on_admitted
        )

    def save(self) -> None:
        if self.services is None:
            return
        self.services.store.save(self.id, self.history, self.start_mode.value)

    def apply_effect(self, effect: InternalEffect) -> tuple[bool, str]:
        return self.effects.apply(self, effect)

    def append_exchange(self, user_text: str, role_text: str | None) -> None:
        """直接追加一问一答；主要用于导入外部历史或测试。"""
        self.history.append(Message("user", user_text))
        self.history.append(Message("assistant", role_text or ""))

    def record_turn(self, intent: TurnIntent, response: RoleResponse) -> None:
        """把已完成的回合写入历史。

        直接对话总是保留触发的输入；角色沉默时不写空的 assistant 消息。
        环境反应/主动发起只在真的说了话时追加 assistant，不伪造 user 消息。
        """
        if intent.kind == REPLY:
            self.history.append(
                Message(
                    "user",
                    intent.trigger.description if intent.trigger else "",
                )
            )
        if response.say:
            self.history.append(Message("assistant", response.say))

    def trim_history(self, keep_recent: int) -> int:
        """裁掉旧历史，只留最近 keep_recent 条；返回裁剪条数。

        摘要/压缩等长期记忆策略不内置，由开发者用 hooks 实现。
        """
        keep_recent = max(0, keep_recent)
        trimmed = max(0, len(self.history) - keep_recent)
        if trimmed:
            self.history = self.history[-keep_recent:] if keep_recent else []
        return trimmed

    def commit_turn(self, intent: TurnIntent, response: RoleResponse) -> None:
        """runtime 的提交接口：写历史并标记活跃；具体存储由 RoleManager 负责。"""
        self.record_turn(intent, response)
        self.mark_active()

    def mark_active(self) -> None:
        self.last_active_at = time.time()

    def view(self) -> RoleView:
        """只读快照；节点状态与队列在表层，不混进角色视图。"""
        return RoleView(
            card=self.card,
            turn_count=self.turn_count,
            last_active_at=self.last_active_at,
            history_tail=tuple(self.history[-6:]),
            start_mode=self.start_mode,
            goals=tuple(self.card.goals),
        )

    def set_start_mode(self, mode: StartMode) -> None:
        self.start_mode = mode

    def patch_card(self, patch: dict) -> tuple[str, ...]:
        """应用角色卡补丁：标量/列表字段替换，*_config 字典合并。

        只认 RoleCard 已声明字段，未知键忽略；应用后刷新派生的上下文/工具
        策略，使 contributor 与工具白名单按新卡读取。返回实际生效字段名。
        """
        config_keys = {
            "context_config",
            "queue_config",
            "tool_config",
            "plugin_config",
        }
        known = {f.name for f in fields(self.card)}
        updates: dict = {}
        for key, value in patch.items():
            if key not in known:
                continue
            if key in config_keys and isinstance(value, dict):
                updates[key] = {**getattr(self.card, key), **value}
            else:
                updates[key] = value
        if not updates:
            return ()
        self.card = replace(self.card, **updates)
        self.profile.card = self.card
        if "context_config" in updates:
            self.profile.context = ContextPolicy.from_dict(self.card.context_config)
        if "tool_config" in updates:
            self.profile.tools = ToolPolicy.from_dict(self.card.tool_config)
        return tuple(sorted(updates))