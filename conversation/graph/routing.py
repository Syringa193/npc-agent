"""边信息修改：通道权限、可见性与定向受众过滤。

本模块只修改或丢弃沿边传递的信息，不生成传播效果，也不修改拓扑边。
权限表由装配方显式提供；传播与边增删分别在 propagation.py / edges.py。
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Any

from conversation.effects import effect_turn_id, internal_cancel
from conversation.permissions import parse_permission, permission_for
from conversation.turn_events import EdgeChanged
from conversation.types import (
    ActivationContext,
    ActivationDecision,
    Effect,
    EffectDrop,
)

from .edges import Edge

GRAPH_ROUTED = "_graph_routed"

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class _DirectedAudience:
    """一个回合的定向受众与身份可见性；空集合表示静默扇出。"""

    targets: frozenset[str]
    visible: bool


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
        self._directed: dict[str, _DirectedAudience] = {}
        self._api: Any = None
        self._roles: Any = None
        self._route_installed = False
        self._edge_sync_installed = False
        self._permissions_installed = False

    # -- 安装与配置 ------------------------------------------------------
    def install(self, api: Any) -> None:
        """注册路由变换、可选激活闸门与改边对账。"""
        if self._api is not None:
            raise RuntimeError("ChannelRouting 已经安装")
        self._api = api
        self._roles = api.views.roles
        self._install_edge_sync()
        if self._enforce_permissions:
            self._install_permissions()
        self._ensure_route()

    def enable_permissions(self) -> None:
        """在已安装的路由层上开启权限校验；已有边配置已同步在权限表中。"""
        self._enforce_permissions = True
        if self._api is None:
            return
        self._install_edge_sync()
        self._install_permissions()
        self._ensure_route()

    def set_permission(
        self, source_id: str, target_id: str, data: dict | None
    ) -> None:
        """显式设置一条通道权限；None 解析为默认拒绝条目。

        与改边对账对称：从可激活降为不可激活的目标，其排队/在途工作由
        跟踪任务投递内部 cancel 清理，wait_idle 会等待这些任务。
        """
        previous = self._permission_snapshot(source_id, target_id)
        self._permissions[(source_id, target_id)] = parse_permission(data)
        self._reconcile_permission_loss(
            source_id, previous, f"permission_changed:{source_id}"
        )

    def remove_permission(self, source_id: str, target_id: str) -> None:
        """删除一条通道权限，并同样触发撤权对账。"""
        previous = self._permission_snapshot(source_id, target_id)
        self._permissions.pop((source_id, target_id), None)
        self._reconcile_permission_loss(
            source_id, previous, f"permission_removed:{source_id}"
        )

    def _reconcile_permission_loss(
        self,
        source: str,
        previous: dict[str, dict | None],
        reason: str,
    ) -> None:
        """只对 granted→denied 的目标派发跟踪的内部取消。"""
        if self._api is None or not self._enforce_permissions:
            return
        for target_id, old in previous.items():
            if target_id == source:
                continue
            if old is None or not old["can_activate"]:
                continue
            permission = permission_for(self._permissions, source, target_id)
            if permission is not None and permission["can_activate"]:
                continue
            self._api.deliver_effect_later(
                internal_cancel(target_id, reason, scope="turn")
            )

    def _permission_snapshot(
        self, source: str, target: str
    ) -> dict[str, dict | None]:
        """记录一次改权前受影响目标的有效权限。"""
        if target == "*":
            if self._api is None:
                return {}
            targets = self._api.views.topology.members()
        else:
            targets = (target,)
        return {
            target_id: permission_for(self._permissions, source, target_id)
            for target_id in targets
        }

    @property
    def permissions(self) -> dict[tuple[str, str], dict]:
        """返回装配方持有的权限表（供 effect guard 等正交组件复用）。"""
        return self._permissions

    @property
    def installed(self) -> bool:
        """是否已经向 PluginAPI 安装激活/路由/改边订阅。"""
        return self._api is not None

    @property
    def audience_enabled(self) -> bool:
        """是否启用定向受众过滤。"""
        return self._audience

    def _ensure_route(self) -> None:
        """需要受众或权限时安装唯一的路由中间件。"""
        if self._route_installed:
            return
        if not (self._audience or self._enforce_permissions):
            return
        self._api.register_route_middleware(self._route)
        self._route_installed = True

    def _install_edge_sync(self) -> None:
        """始终把改边配置同步进权限表，启用开关只决定是否拦截。"""
        if self._edge_sync_installed:
            return
        self._api.on_event(EdgeChanged, self._on_edge_changed)
        self._edge_sync_installed = True

    def _install_permissions(self) -> None:
        """安装通道激活闸门；改边对账已在 routing 安装时常驻。"""
        if self._permissions_installed:
            return
        self._install_edge_sync()
        self._api.register_activation_policy(self._activation_policy)
        self._permissions_installed = True

    # -- 路由变换 --------------------------------------------------------
    def _classify(
        self, effect: Effect
    ) -> tuple[bool, bool, EffectDrop | None]:
        """返回 (visible, directed, drop)；权限按源/目标实时查表。

        directed 命中时默认匿名；显式请求的 visible 仍受通道 visible
        权限约束，权限关闭时不能借定向发言恢复身份。
        """
        entry = (
            self._directed.get(effect_turn_id(effect))
            if self._audience
            else None
        )
        directed = entry is not None
        if entry is not None and effect.target_id not in entry.targets:
            return True, True, EffectDrop(effect, "outside_audience")
        visible = entry.visible if entry is not None else True
        if self._enforce_permissions:
            permission = permission_for(
                self._permissions, effect.source_id, effect.target_id
            )
            if permission is None or not permission["can_activate"]:
                return visible, directed, EffectDrop(
                    effect, "channel_denied"
                )
            if not permission["visible"]:
                visible = False
        return visible, directed, None

    def prepare(self, edge: Edge, effect: Effect) -> Effect | EffectDrop | None:
        """按定向受众、通道权限与边 transform 处理 Graph 生成的效果。"""
        visible, directed, rejected = self._classify(effect)
        if rejected is not None:
            return rejected
        if edge.transform is not None:
            original = effect
            try:
                effect = edge.transform(effect)
            except Exception:
                log.exception("[%s] edge transform 失败", edge.source_id)
                return EffectDrop(effect, "edge_transform_error")
            if effect is None:
                return None
            if not isinstance(effect, Effect):
                return EffectDrop(effect, "edge_transform_invalid")
            if (
                effect.source_id != original.source_id
                or effect.target_id != original.target_id
            ):
                return EffectDrop(effect, "edge_transform_retarget")
        meta = dict(effect.meta)
        if self._route_installed:
            meta[GRAPH_ROUTED] = True
        if directed:
            meta["relation"] = "direct"
        if not visible:
            meta["visible"] = False
        return replace(effect, meta=meta)

    def _route(self, effect: Effect) -> Effect | EffectDrop | None:
        """处理绕过 Graph 的外部 speech；Graph 已处理的效果放行并清除内部标记。"""
        if effect.meta.get(GRAPH_ROUTED):
            meta = {
                key: value
                for key, value in effect.meta.items()
                if key != GRAPH_ROUTED
            }
            return replace(effect, meta=meta)
        if effect.kind != "speech":
            return effect
        visible, directed, rejected = self._classify(effect)
        if rejected is not None:
            return rejected
        meta = dict(effect.meta)
        if directed:
            meta["relation"] = "direct"
        if not visible:
            meta["visible"] = False
        return replace(effect, meta=meta)

    async def _activation_policy(
        self, context: ActivationContext
    ) -> ActivationDecision:
        """角色来源的触发必须拥有 can_activate；外部来源默认放行。"""
        source_id = context.trigger.source_id or ""
        if not source_id or source_id == context.role_id:
            return ActivationDecision(True, reason="external_source")
        if self._roles.get(source_id) is None:
            return ActivationDecision(True, reason="external_source")
        permission = permission_for(self._permissions, source_id, context.role_id)
        if permission and permission["can_activate"]:
            return ActivationDecision(True, reason="channel_allowed")
        return ActivationDecision(False, reason="channel_denied")

    def direct(
        self,
        turn_id: str,
        targets: Iterable[str],
        *,
        visible: bool = False,
    ) -> None:
        """标记一个回合的话语受众与身份可见性；空集合表示静默扇出。

        visible=False 保持既有的匿名定向语义；显式 True 让目标知道来源，
        但仍只投递给 targets。
        """
        self._directed[turn_id] = _DirectedAudience(
            frozenset(targets), bool(visible)
        )

    def clear(self, turn_id: str) -> None:
        """清除一个回合的受众标记。"""
        self._directed.pop(turn_id, None)

    # -- 改边对账 --------------------------------------------------------
    async def _on_edge_changed(self, event: EdgeChanged) -> None:
        """改边后更新权限表，并取消失去激活权限目标的工作。"""
        source, target = event.source_id, event.target_id
        previous = self._permission_snapshot(source, target)
        if event.config is None:
            self._permissions.pop((source, target), None)
        else:
            self._permissions[(source, target)] = parse_permission(event.config)
        self._reconcile_permission_loss(
            source, previous, f"edge_changed:{event.reason or source}"
        )

    def snapshot(self) -> dict[str, Any]:
        """返回路由开关、权限数量与定向回合数量。"""
        return {
            "audience": self._audience,
            "enforce_permissions": self._enforce_permissions,
            "permissions": len(self._permissions),
            "directed_turns": len(self._directed),
        }


__all__ = ["ChannelRouting"]
