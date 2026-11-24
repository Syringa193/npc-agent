"""可替换预设：把正交默认组件组装成 minimal/standard/causal/full。

预设只安装组件，不建图、不从活角色推断权限。拓扑与通道权限由游戏通过
ChannelPlan 显式提供；排序与就绪策略可独立组合，ordering 与 priority 可以
同时启用。权限组件必须显式接收 channel_permissions。
"""

from __future__ import annotations

from dataclasses import dataclass

from conversation.plugins.api import PluginAPI
from conversation.plugins.defaults.default_actions import install_actions
from conversation.plugins.defaults.audience import AudiencePlugin
from conversation.plugins.defaults.card_updates import install_card_updates
from conversation.plugins.defaults.edge_permissions import EdgePermissionsPlugin
from conversation.plugins.defaults.effect_guard import EffectGuardPlugin
from conversation.plugins.defaults.intake import install_intake
from conversation.plugins.defaults.ordering import install_ordering
from conversation.plugins.defaults.priority import install_priority_ordering
from conversation.plugins.defaults.propagation import install_propagation
from conversation.role.hooks.api import RoleHookAPI
from conversation.role.hooks.defaults.memory import (
    MemoryStore,
    install as install_memory,
)


@dataclass
class PresetStack:
    """预设句柄：持有插件 API、角色钩子与可选默认组件。"""

    api: PluginAPI
    role_api: RoleHookAPI
    memory: MemoryStore
    audience: AudiencePlugin
    edge_permissions: EdgePermissionsPlugin | None = None
    effect_guard: EffectGuardPlugin | None = None
    components: tuple[str, ...] = ()

    def close(self) -> None:
        """逆序关闭角色钩子与表层插件注册。"""
        self.role_api.close()
        self.api.close()


_PRESETS: dict[str, dict[str, bool]] = {
    "minimal": {
        "actions": False,
        "card_updates": False,
        "intake": False,
        "propagation": False,
        "audience": False,
        "memory": False,
        "ordering": False,
        "priority": False,
        "edge_permissions": False,
        "effect_guard": False,
    },
    "standard": {
        "actions": True,
        "card_updates": True,
        "intake": True,
        "propagation": True,
        "audience": True,
        "memory": True,
        "ordering": False,
        "priority": False,
        "edge_permissions": False,
        "effect_guard": False,
    },
    "causal": {
        "actions": True,
        "card_updates": True,
        "intake": True,
        "propagation": True,
        "audience": True,
        "memory": True,
        "ordering": True,
        "priority": False,
        "edge_permissions": False,
        "effect_guard": False,
    },
    "full": {
        "actions": True,
        "card_updates": True,
        "intake": True,
        "propagation": True,
        "audience": True,
        "memory": True,
        "ordering": True,
        "priority": False,
        "edge_permissions": True,
        "effect_guard": True,
    },
}


def _resolve(preset: str, **overrides: bool | None) -> dict[str, bool]:
    """按预设解析开关；显式布尔值覆盖预设。"""
    if preset not in _PRESETS:
        raise ValueError(f"未知预设: {preset}")
    config = dict(_PRESETS[preset])
    for key, value in overrides.items():
        if value is not None:
            config[key] = bool(value)
    return config


def install_preset(
    pipeline,
    *,
    preset: str = "standard",
    memory_store: MemoryStore | None = None,
    actions: bool | None = None,
    card_updates: bool | None = None,
    intake: bool | None = None,
    propagation: bool | None = None,
    audience: bool | None = None,
    memory: bool | None = None,
    ordering: bool | None = None,
    priority: bool | None = None,
    edge_permissions: bool | None = None,
    effect_guard: bool | None = None,
    channel_permissions: dict | None = None,
) -> PresetStack:
    """安装正交默认组合；权限组件必须使用装配方显式提供的通道表。"""
    config = _resolve(
        preset,
        actions=actions,
        card_updates=card_updates,
        intake=intake,
        propagation=propagation,
        audience=audience,
        memory=memory,
        ordering=ordering,
        priority=priority,
        edge_permissions=edge_permissions,
        effect_guard=effect_guard,
    )
    needs_permissions = config["edge_permissions"] or config["effect_guard"]
    if needs_permissions and channel_permissions is None:
        raise ValueError("启用权限组件时必须显式提供 channel_permissions")

    api = pipeline.make_api()
    components: list[str] = []

    if config["actions"]:
        install_actions(api)
        components.append("actions")
    if config["card_updates"]:
        install_card_updates(api)
        components.append("card_updates")
    if config["intake"]:
        install_intake(api)
        components.append("intake")
    if config["propagation"]:
        install_propagation(api)
        components.append("propagation")
    if config["ordering"]:
        install_ordering(api)
        components.append("ordering")
    if config["priority"]:
        install_priority_ordering(api)
        components.append("priority")

    audience_plugin = AudiencePlugin()
    if config["audience"]:
        audience_plugin.install(api)
        components.append("audience")

    permissions_plugin = None
    guard_plugin = None
    if config["edge_permissions"]:
        permissions_plugin = EdgePermissionsPlugin(
            permissions=channel_permissions
        )
        permissions_plugin.install(api)
        components.append("edge_permissions")
    if config["effect_guard"]:
        guard_plugin = EffectGuardPlugin(permissions=channel_permissions)
        guard_plugin.install(api)
        components.append("effect_guard")

    role_api = pipeline.make_role_hooks_api()
    if config["memory"]:
        store = install_memory(role_api, memory_store)
        components.append("memory")
    else:
        store = memory_store or MemoryStore()

    return PresetStack(
        api=api,
        role_api=role_api,
        memory=store,
        audience=audience_plugin,
        edge_permissions=permissions_plugin,
        effect_guard=guard_plugin,
        components=tuple(components),
    )
