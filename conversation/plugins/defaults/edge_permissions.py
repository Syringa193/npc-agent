"""边权限插件：激活许可、话语可见性与失去权限时的取消。

核心边只是纯通道。本插件解释 channel 配置中的 can_activate/visible，
不处理模型效果的 writes/max_effects；那属于 effect_guard 的正交职责。
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from conversation.types import ActivationContext, Effect
from conversation.turn_events import EdgeChanged


def parse_permission(data: dict | None) -> dict:
    """解析一条通道权限；模型写权限缺省拒绝，效果配额缺省为 2。"""
    data = data or {}
    writes = data.get("writes", ())
    if isinstance(writes, str):
        writes = (writes,)
    return {
        "visible": bool(data.get("visible", True)),
        "can_activate": bool(data.get("can_activate", False)),
        "writes": frozenset(str(kind) for kind in writes),
        "max_effects": max(0, int(data.get("max_effects", 2))),
    }


class EdgePermissionsPlugin:
    """按通道权限控制激活、话语路由与改边取消。"""

    def __init__(self, *, permissions: dict[tuple[str, str], dict]) -> None:
        """保存装配方提供的权限表。"""
        self._permissions = permissions
        self._api = None
        self._roles = None
        self._topology = None

    def install(self, api: Any) -> None:
        """注册激活闸门、路由中间件与改边订阅。"""
        self._api = api
        self._roles = api.views.roles
        self._topology = api.views.topology
        api.register_activation_policy(self._activation_policy)
        api.register_route_middleware(self._middleware)
        api.on_event(EdgeChanged, self._on_edge_changed)

    def _permission(self, source: str, target: str) -> dict | None:
        """取精确权限条目；不存在时回退到该源的通配权限。"""
        return self._permissions.get((source, target)) or self._permissions.get(
            (source, "*")
        )

    async def _activation_policy(self, context: ActivationContext) -> bool:
        """角色来源的触发必须拥有 can_activate；外部来源默认放行。"""
        source_id = context.trigger.source_id or ""
        if not source_id or source_id == context.role_id:
            return True
        if self._roles.get(source_id) is None:
            return True
        permission = self._permission(source_id, context.role_id)
        return bool(permission and permission["can_activate"])

    def _middleware(self, effect: Effect) -> Effect | None:
        """无激活权限的话语不传播；不可见话语隐藏来源。"""
        if effect.kind != "speech":
            return effect
        permission = self._permission(effect.source_id, effect.target_id)
        if permission is None or not permission["can_activate"]:
            return None
        if not permission["visible"]:
            return replace(effect, meta={**effect.meta, "visible": False})
        return effect

    async def _on_edge_changed(self, event: EdgeChanged) -> None:
        """改边后更新权限表，并取消失去激活权限目标的工作。"""
        source, target = event.source_id, event.target_id
        if event.config is None:
            self._permissions.pop((source, target), None)
        else:
            self._permissions[(source, target)] = parse_permission(event.config)
        members = (
            self._topology.members() if target == "*" else (target,)
        )
        for target_id in members:
            permission = self._permission(source, target_id)
            if permission is not None and permission["can_activate"]:
                continue
            await self._api.deliver_effect(
                Effect(
                    source_id="edge_permissions",
                    target_id=target_id,
                    kind="cancel",
                    reason=f"edge_changed:{event.reason or source}",
                )
            )
