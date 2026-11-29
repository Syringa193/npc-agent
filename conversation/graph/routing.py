"""边信息修改：通道权限、可见性与定向受众过滤。

本模块只修改或丢弃沿边传递的信息，不生成传播效果，也不修改拓扑边。
权限表由装配方显式提供；传播与边增删分别在 propagation.py / edges.py。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from typing import Any

from conversation.turn_events import EdgeChanged
from conversation.types import (
    Activation,
    ActivationContext,
    Effect,
    EffectDrop,
)


def parse_permission(data: dict | None) -> dict:
    """解析通道权限；缺省拒绝激活，非法可见性与写权限按关闭处理。"""
    data = data if isinstance(data, dict) else {}
    visible = data.get("visible", True)
    if not isinstance(visible, bool):
        visible = False
    can_activate = data.get("can_activate", False)
    if not isinstance(can_activate, bool):
        can_activate = False
    writes = data.get("writes", ())
    if isinstance(writes, str):
        writes = (writes,)
    elif not isinstance(writes, (list, tuple, set, frozenset)):
        writes = ()
    max_effects = _non_negative_int(data.get("max_effects", 2))
    return {
        "visible": visible,
        "can_activate": can_activate,
        "writes": frozenset(kind for kind in writes if isinstance(kind, str) and kind),
        "max_effects": max_effects,
    }


def _non_negative_int(value: Any) -> int:
    """解析非负整数配置；布尔、浮点小数与非法值一律按 0。"""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float):
        return max(0, int(value)) if value.is_integer() else 0
    if isinstance(value, str):
        try:
            return max(0, int(value))
        except ValueError:
            return 0
    return 0


class ChannelRouting:
    """按通道权限与定向受众修改 speech，不负责传播或增删边。"""

    def __init__(
        self,
        *,
        permissions: dict[tuple[str, str], dict] | None = None,
        audience: bool = True,
        enforce_permissions: bool = False,
    ) -> None:
        """保存权限表与两个路由开关。"""
        self._permissions = permissions if permissions is not None else {}
        self._audience = bool(audience)
        self._enforce_permissions = bool(enforce_permissions)
        self._directed: dict[str, set[str]] = {}
        self._api: Any = None
        self._roles: Any = None
        self._route_installed = False
        self._permissions_installed = False

    # -- 安装与配置 ------------------------------------------------------
    def install(self, api: Any) -> None:
        """注册路由变换、可选激活闸门与改边对账。"""
        if self._api is not None:
            raise RuntimeError("ChannelRouting 已经安装")
        self._api = api
        self._roles = api.views.roles
        if self._enforce_permissions:
            self._install_permissions()
        self._ensure_route()

    def enable_permissions(
        self, permissions: dict[tuple[str, str], dict] | None = None
    ) -> None:
        """在已安装的路由层上追加或替换权限表。"""
        if permissions is not None:
            self._permissions = permissions
        self._enforce_permissions = True
        if self._api is None:
            return
        self._install_permissions()
        self._ensure_route()

    def set_permission(
        self, source_id: str, target_id: str, data: dict | None
    ) -> None:
        """显式设置一条通道权限；None 解析为默认拒绝条目。"""
        self._permissions[(source_id, target_id)] = parse_permission(data)

    def remove_permission(self, source_id: str, target_id: str) -> None:
        """删除一条通道权限。"""
        self._permissions.pop((source_id, target_id), None)

    @property
    def permissions(self) -> dict[tuple[str, str], dict]:
        """返回装配方持有的权限表（供 effect guard 等正交组件复用）。"""
        return self._permissions

    def _ensure_route(self) -> None:
        """需要受众或权限时安装唯一的路由中间件。"""
        if self._route_installed:
            return
        if not (self._audience or self._enforce_permissions):
            return
        self._api.register_route_middleware(self._route)
        self._route_installed = True

    def _install_permissions(self) -> None:
        """安装通道激活闸门与改边对账。"""
        if self._permissions_installed:
            return
        self._api.register_activation_policy(self._activation_policy)
        self._api.on_event(EdgeChanged, self._on_edge_changed)
        self._permissions_installed = True

    # -- 路由变换 --------------------------------------------------------
    def _route(self, effect: Effect) -> Effect | EffectDrop | None:
        """按通道权限与定向受众过滤 speech，必要时隐藏来源。"""
        if effect.kind != "speech":
            return effect
        turn_id = str(effect.meta.get("turn_id", effect.meta.get("origin_turn_id", "")))
        allowed = self._directed.get(turn_id)
        visible = True
        if allowed is not None:
            if effect.target_id not in allowed:
                return EffectDrop(effect, "outside_audience")
            visible = False
        if self._enforce_permissions:
            permission = self._permission(effect.source_id, effect.target_id)
            if permission is None or not permission["can_activate"]:
                return EffectDrop(effect, "channel_denied")
            if not permission["visible"]:
                visible = False
        if not visible:
            return replace(effect, meta={**effect.meta, "visible": False})
        return effect

    async def _activation_policy(
        self, context: ActivationContext
    ) -> Activation:
        """角色来源的触发必须拥有 can_activate；外部来源默认放行。"""
        source_id = context.trigger.source_id or ""
        if not source_id or source_id == context.role_id:
            return Activation.AUTO
        if self._roles.get(source_id) is None:
            return Activation.AUTO
        permission = self._permission(source_id, context.role_id)
        if permission and permission["can_activate"]:
            return Activation.AUTO
        return Activation.NEVER

    def _permission(self, source: str, target: str) -> dict | None:
        """取精确权限条目；不存在时回退到该源的通配权限。"""
        return self._permissions.get((source, target)) or self._permissions.get(
            (source, "*")
        )

    def direct(self, turn_id: str, targets: Iterable[str]) -> None:
        """标记一个回合的话语受众；空集合表示静默扇出。"""
        self._directed[turn_id] = set(targets)

    def clear(self, turn_id: str) -> None:
        """清除一个回合的受众标记。"""
        self._directed.pop(turn_id, None)

    # -- 改边对账 --------------------------------------------------------
    async def _on_edge_changed(self, event: EdgeChanged) -> None:
        """改边后更新权限表，并取消失去激活权限目标的工作。"""
        source, target = event.source_id, event.target_id
        if event.config is None:
            self._permissions.pop((source, target), None)
        else:
            self._permissions[(source, target)] = parse_permission(event.config)
        members = (
            self._api.views.topology.members() if target == "*" else (target,)
        )
        for target_id in members:
            if target_id == source:
                continue
            permission = self._permission(source, target_id)
            if permission is not None and permission["can_activate"]:
                continue
            await self._api.deliver_effect(
                Effect(
                    source_id="",
                    target_id=target_id,
                    kind="cancel",
                    reason=f"edge_changed:{event.reason or source}",
                    meta={"runtime_internal": True},
                )
            )

    def snapshot(self) -> dict[str, Any]:
        """返回路由开关、权限数量与定向回合数量。"""
        return {
            "audience": self._audience,
            "enforce_permissions": self._enforce_permissions,
            "permissions": len(self._permissions),
            "directed_turns": len(self._directed),
        }


__all__ = ["ChannelRouting", "parse_permission"]
