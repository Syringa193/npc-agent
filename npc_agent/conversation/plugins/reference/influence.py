"""影响插件：把“谁能激活谁、谁能写谁”的权限语义从核心移到这里。

核心边只是 source/target 纯通道。本插件持有一张权限表（来自角色卡的
plugin_config["influence"] 或外部装配），并注册扩展点来解释消息：

- before_activate 闸门：角色来源的感知事件需要 can_activate 权限才激活；
- 边中间件：话语传播按 can_activate 丢弃/标记激活，并设置可见性；
- 效果投递：cancel 取消目标回合，其余 kind 按 writes/max_effects 校验后交给
  目标角色的效果注册表（核心默认空，语义由开发者注册）；
- EdgeChanged 观察：改图时对账收权。

不安装本插件时，核心默认没有边、没有权限、没有内部效果——角色之间互不
影响，只能走“输出层 -> 游戏 -> 输入层”。这正是游戏权威的最小核心。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from npc_agent.conversation.graph import Edge, EdgeSet
from npc_agent.conversation.graph.messages import (
    EffectMessage,
    PerceivedMessage,
    SpeechMessage,
)
from npc_agent.conversation.plugins.types import (
    ActivationContext,
    DeliveryResult,
)
from npc_agent.shared.internal_effect import InternalEffect
from npc_agent.shared.events import EventStream
from npc_agent.shared.turn import (
    EdgeChanged,
    InternalEffectApplied,
    InternalEffectRejected,
    TurnCanceled,
    TurnPhase,
)

log = logging.getLogger(__name__)


def parse_config(data: dict | None) -> dict:
    """把一条 influence 配置解析成权限条目（核心不认识这些字段）。"""
    data = data or {}
    # 不在这里过滤 kind：新效果由 EffectRegistry 注册，权限表只做精确匹配。
    writes = frozenset(str(w) for w in (data.get("writes") or []))
    return {
        "writes": writes,
        "max_effects": max(0, int(data.get("max_effects", 2))),
        "visible": bool(data.get("visible", True)),
        "can_activate": bool(data.get("can_activate", False)),
    }


def permissions_from_cards(cards: list[Any]) -> dict[tuple[str, str], dict]:
    perms: dict[tuple[str, str], dict] = {}
    for card in cards:
        influence = (card.plugin_config or {}).get("influence", {})
        for target, config in influence.items():
            perms[(card.id, str(target))] = parse_config(config)
    return perms


def edges_from_permissions(permissions: dict[tuple[str, str], dict]) -> EdgeSet:
    edges = EdgeSet()
    for source, target in permissions:
        edges.add_edge(Edge(source, target))
    return edges


class Channels:
    """装配助手：同时维护纯边与权限表，供外部/场景建图。"""

    def __init__(
        self, edges: EdgeSet, permissions: dict[tuple[str, str], dict]
    ) -> None:
        self._edges = edges
        self._permissions = permissions

    def add(self, source: str, target: str, **config: Any) -> None:
        self._edges.add_edge(Edge(source, target))
        self._permissions[(source, target)] = parse_config(config)

    def remove(self, source: str, target: str) -> None:
        self._edges.remove_edge(source, target)
        self._permissions.pop((source, target), None)


class InfluencePlugin:
    def __init__(
        self,
        *,
        roles: Any,
        events: EventStream,
        runtime: Any,
        permissions: dict[tuple[str, str], dict],
    ) -> None:
        self._roles = roles
        self._events = events
        self._runtime = runtime
        self._permissions = permissions
        self._counts: dict[tuple[str, str, str], int] = {}

    # ------------------------------------------------------------------
    # 安装（经 PluginAPI 记账，api.close() 可撤销）
    # ------------------------------------------------------------------

    def install(self, api: Any) -> None:
        # cancel 由本插件直接处理（不经注册表），但登记 kind 让解析器接受它。
        self._runtime.plugins.effects.register_kind("cancel", "取消目标回合")
        api.register_activation_policy(self._activation_policy)
        api.register_route_middleware(self._middleware)
        api.register_delivery_handler(EffectMessage, self._handler)
        api.register_reconcile_policy(self._reconcile_policy)

    def _permission(self, source: str, target: str) -> dict | None:
        perm = self._permissions.get((source, target))
        if perm is not None:
            return perm
        return self._permissions.get((source, "*"))

    # ------------------------------------------------------------------
    # 激活权限闸门 + 边中间件
    # ------------------------------------------------------------------

    async def _activation_policy(self, context: ActivationContext) -> bool:
        role_id = context.role_id
        source_id = context.event.source_id or ""
        if not source_id or source_id == role_id:
            return True
        if self._roles.get(source_id) is None:
            return True  # 外部来源默认可以触发
        perm = self._permission(source_id, role_id)
        return bool(perm and perm["can_activate"])

    def _middleware(self, edge, message):
        perm = self._permission(edge.source_id, edge.target_id)
        message = replace(message, visible=perm["visible"] if perm else True)
        if isinstance(message, (EffectMessage, PerceivedMessage)):
            return message  # 效果/系统消息直通，权限由投递相位校验
        if isinstance(message, SpeechMessage):
            if perm and perm["can_activate"]:
                return message.with_activation()
            return None  # 没有激活权限的话语不传播
        return message

    # ------------------------------------------------------------------
    # 效果投递：cancel 由本插件处理，其余交给目标效果注册表
    # ------------------------------------------------------------------

    async def _handler(self, target, message, topology):
        effect = message.effect
        proposed = InternalEffect(
            source_id=message.source_id,
            target_id=target.id,
            kind=effect.kind,
            text=effect.text,
            reason=effect.reason,
            data=effect.data,
        )
        applied = await self._apply_proposed(proposed, message.turn_id)
        return DeliveryResult(keep=False, activate=False, applied=tuple(applied))

    async def _apply_proposed(
        self, effect: InternalEffect, turn_id: str
    ) -> list[InternalEffect]:
        if not self._runtime.topology.has_member(effect.target_id):
            await self._reject(effect, "unknown_target", turn_id)
            return []
        perm = self._permission(effect.source_id, effect.target_id)
        if perm is None:
            await self._reject(effect, "no_influence_edge", turn_id)
            return []
        key = (effect.source_id, effect.target_id, turn_id)
        attempts = self._counts.get(key, 0)
        self._counts[key] = attempts + 1
        if attempts >= perm["max_effects"]:
            await self._reject(effect, "too_many_effects", turn_id)
            return []
        if effect.kind not in perm["writes"]:
            await self._reject(effect, "effect_not_allowed", turn_id)
            return []

        ok, reason = await self._apply_one(effect, turn_id)
        if not ok:
            await self._reject(effect, reason, turn_id)
            return []
        return [effect]

    async def _apply_one(
        self, effect: InternalEffect, turn_id: str
    ) -> tuple[bool, str]:
        role_runtime = self._runtime.get_role_runtime(effect.target_id)
        if role_runtime is None:
            return False, "unknown_target"
        if effect.kind == "cancel":
            return await self._cancel_role(role_runtime, effect.source_id, turn_id)
        ok, reason = role_runtime.apply_effect(effect)
        if not ok:
            return False, reason
        await self._events.emit(InternalEffectApplied(effect, turn_id))
        return True, ""

    async def _cancel_role(
        self, role_runtime, source: str, turn_id: str
    ) -> tuple[bool, str]:
        scheduler = self._runtime.scheduler
        if (
            role_runtime.phase in (TurnPhase.DISPATCHING, TurnPhase.COMPLETED)
            and role_runtime.current_token is not None
        ):
            return False, "target_committed"
        if role_runtime.current_token is None and not scheduler.queued_turns(role_runtime.id):
            return False, "target_idle"
        reason = f"canceled_by:{source}"
        role_runtime.supersede(reason)
        for entry in scheduler.cancel_queued(role_runtime.id):
            await self._events.emit(
                TurnCanceled(role_runtime.id, entry.token.turn_id, TurnPhase.QUEUED, reason)
            )
        await self._events.emit(
            InternalEffectApplied(
                InternalEffect(source, role_runtime.id, "cancel"), turn_id
            )
        )
        return True, ""

    async def _reject(
        self, effect: InternalEffect, reason: str, turn_id: str
    ) -> None:
        await self._events.emit(InternalEffectRejected(effect, reason, turn_id))

    # ------------------------------------------------------------------
    # 改图对账
    # ------------------------------------------------------------------

    def _reconcile_policy(self, event: EdgeChanged) -> list[str]:
        """通用对账策略：先更新权限表，再返回失去激活权限的目标。

        由 runtime 控制面改边时统一调用（register_reconcile_policy）；
        核心负责汇总各插件目标并 reconcile，本插件只解释自己的权限语义。
        """
        source, target = event.source_id, event.target_id
        if event.config is None:
            self._permissions.pop((source, target), None)
        else:
            self._permissions[(source, target)] = parse_config(event.config)
        targets = (
            list(self._runtime.topology.members()) if target == "*" else [target]
        )
        return [
            tid
            for tid in targets
            if (perm := self._permission(source, tid)) is None
            or not perm["can_activate"]
        ]