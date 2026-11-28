"""角色门面：声明式角色卡、派生策略、历史与原子写入。

Role 只拥有“我是谁、我知道什么、我说过什么”和写入不变量；上下文、模型、
记忆、压缩、解析、路由、工具与注册表都由 RoleServices 组合。感知到达即记录并
持久化，是否开工由 RoleRuntime 决定；台词在持久化提交点写入历史。每条历史带
单调 seq，供 Turn 记录 knowledge_upto。
"""

from __future__ import annotations

import copy
from dataclasses import replace
from typing import TYPE_CHECKING

from conversation.role.protocols import AgentTurnHost
from conversation.role.types import (
    AgentTurnOutcome,
    ContextPolicy,
    HistoryEntry,
    RoleCard,
    RolePatch,
    RoleView,
    ToolPolicy,
    TurnToken,
)

if TYPE_CHECKING:
    from conversation.role.services import RoleServices


class Role:
    """角色状态与不变量的唯一所有者。

    Role 持有声明式卡、私有历史和知识 seq，并从卡实时派生策略；上下文、模型、
    工具与存档等能力由 RoleServices 组合。写入口只有 apply 与 record_observation。
    """

    def __init__(
        self,
        card: RoleCard,
        history: list[HistoryEntry] | None = None,
    ) -> None:
        """用角色卡与已有历史组装角色；运行期服务随后注入。"""
        self._card = card
        self._history: list[HistoryEntry] = list(history or [])
        self._seq = max((entry.seq for entry in self._history), default=0)
        self._services: RoleServices | None = None
        # 打开角色时就校验配置形状，避免错误延迟到首回合
        ContextPolicy.from_dict(card.context_config)
        ToolPolicy.from_dict(card.tool_config)

    @property
    def id(self) -> str:
        """角色唯一标识。"""
        return self._card.id

    @property
    def card(self) -> RoleCard:
        """当前声明式角色卡。"""
        return self._card

    @property
    def context_policy(self) -> ContextPolicy:
        """从当前角色卡实时派生的上下文策略；不保存独立状态。"""
        return ContextPolicy.from_dict(self._card.context_config)

    @property
    def tool_policy(self) -> ToolPolicy:
        """从当前角色卡实时派生的工具策略；不保存独立状态。"""
        return ToolPolicy.from_dict(self._card.tool_config)

    @property
    def turn_count(self) -> int:
        """已提交的 dialogue 条目数（观察条目不计入）。"""
        return sum(1 for entry in self._history if entry.kind == "dialogue")

    @property
    def last_seq(self) -> int:
        """当前知识序号；Turn 用它记录本回合实际看到了哪一步。"""
        return self._seq

    def attach_services(self, services: RoleServices) -> None:
        """注入角色运行期服务。"""
        self._services = services

    def response_schema(self) -> dict:
        """返回当前角色模型输出协议 schema；具体拼装由 Services 适配。"""
        return self._require_services().response_schema(self)

    def _require_services(self) -> RoleServices:
        """返回已装配的服务；未装配时抛出运行时错误。"""
        if self._services is None:
            raise RuntimeError(f"角色 {self.id} 未配置 RoleServices")
        return self._services

    async def run_turn(
        self,
        intent_kind: str,
        trigger: dict,
        token: TurnToken,
        role_runtime: AgentTurnHost,
    ) -> AgentTurnOutcome:
        """准备并执行一个角色回合，返回尚未提交的 AgentTurnOutcome。

        这里只协调上下文、模型与工具循环，不写历史、不发 effect、不交付输出；
        提交与交付由外层 Turn 控制。
        """
        return await self._require_services().execute_turn(
            self, intent_kind, trigger, token, role_runtime
        )

    # -- 历史写入与序号 --------------------------------------------------
    def _next_seq(self) -> int:
        """分配下一个角色内知识序号。"""
        self._seq += 1
        return self._seq

    def record_observation(self, entry: HistoryEntry) -> None:
        """把一条中立观察写入历史并立即持久化，不开回合也会记录。"""
        self.apply(RolePatch(history=(entry,)))

    def apply(self, patch: RolePatch) -> RolePatch:
        """原子应用角色补丁，并返回带实际 seq 的历史副本。

        先同步应用声明式 updates，再追加历史并保存；保存失败时回滚卡、历史与
        seq，且不发布任何提交事实。seq 只能由 Role 在提交点统一分配。
        """
        if not patch.updates and not patch.history:
            return patch
        if patch.updates and self._services is None:
            raise RuntimeError(f"角色 {self.id} 未配置 RoleServices")
        prev_card = copy.deepcopy(self._card) if patch.updates else None
        prev_seq = self._seq
        prev_len = len(self._history)
        stored: list[HistoryEntry] = []
        try:
            if patch.updates:
                self._services.apply_updates(self, patch.updates)
            for entry in patch.history:
                item = replace(copy.deepcopy(entry), seq=self._next_seq())
                self._history.append(item)
                stored.append(item)
            if patch.history:
                self._save()
        except Exception:
            del self._history[prev_len:]
            if prev_card is not None:
                self._card = prev_card
            self._seq = prev_seq
            raise
        return RolePatch(
            history=tuple(copy.deepcopy(stored)),
            updates=tuple(copy.deepcopy(patch.updates)),
        )

    def update_card(self, updates: dict) -> tuple[str, ...]:
        """按白名单更新角色卡，id 不可变，开放配置字典采用合并语义。

        先构造新卡并校验 context/tool 配置，再整体替换，避免非法配置污染活角色；
        返回实际生效字段，未知字段静默忽略。
        """
        mutable = {
            "name",
            "persona",
            "goals",
            "secrets",
            "fallback_lines",
            "data",
            "context_config",
            "tool_config",
            "plugin_config",
        }
        config_keys = {"data", "context_config", "tool_config", "plugin_config"}
        applied: dict = {}
        for key, value in updates.items():
            if key not in mutable:
                continue
            if key in config_keys:
                if not isinstance(value, dict):
                    raise ValueError(f"角色卡字段 {key} 必须是字典")
                applied[key] = {**getattr(self.card, key), **value}
            else:
                applied[key] = value
        if not applied:
            return ()
        new_card = replace(self.card, **applied)
        # 先校验配置形状，避免卡已替换后派生策略才失败
        if "context_config" in applied:
            ContextPolicy.from_dict(new_card.context_config)
        if "tool_config" in applied:
            ToolPolicy.from_dict(new_card.tool_config)
        self._card = new_card
        return tuple(sorted(applied))

    def history_snapshot(self, limit: int | None = None) -> tuple[HistoryEntry, ...]:
        """返回与活角色独立的历史快照，并支持 limit。"""
        if limit is None:
            entries = tuple(self._history)
        elif limit <= 0:
            return ()
        else:
            entries = tuple(self._history[-limit:])
        return copy.deepcopy(entries)

    def view(self) -> RoleView:
        """返回跨层只读快照；节点状态与队列不混进角色视图。"""
        return RoleView(
            card=copy.deepcopy(self.card),
            turn_count=self.turn_count,
        )

    def _save(self) -> None:
        """通过 Services 把当前历史写入存档；未装配服务时不做任何事。"""
        if self._services is not None:
            self._services.save_history(self.id, tuple(self._history))
