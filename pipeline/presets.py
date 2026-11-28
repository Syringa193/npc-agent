"""可替换预设：把正交默认组件组装成 minimal/standard/causal/full。

预设只安装组件，不建图、不从活角色推断权限。拓扑与通道权限由游戏通过
ChannelPlan 显式提供；传播、路由（受众/通道权限）与调度策略分别安装，
因果与优先级可独立组合并同时启用。权限组件必须显式接收 channel_permissions。
默认实现位于 runtime/graph/scheduler/actions/effects，不在 plugins/defaults。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from conversation.actions import install_actions
from conversation.effects import EffectGuardPlugin, install_card_updates
from conversation.graph.propagation import SpeechPropagation
from conversation.graph.routing import ChannelRouting
from conversation.plugins.api import PluginAPI
from conversation.runtime.activation import install_activation
from conversation.scheduler.causal import install_causal
from conversation.scheduler.priority import install_priority
from conversation.role.hooks.api import RoleHookAPI
from conversation.role.protocols import MemoryStrategy
from conversation.role.store.memory import MemoryService, install as install_memory

if TYPE_CHECKING:
    from pipeline.core import Pipeline


@dataclass
class PresetStack:
    """预设装配句柄，拥有表层 API、角色钩子 API 与可选默认组件。

    close 先关闭角色钩子再关闭表层 API，不按安装逆序；memory 只对默认
    MemoryService 暴露 store，自定义 MemoryStrategy 不要求具有该属性。
    """

    api: PluginAPI
    role_api: RoleHookAPI
    memory: Any | None
    memory_strategy: MemoryStrategy | None
    routing: ChannelRouting | None = None
    propagation: SpeechPropagation | None = None
    effect_guard: EffectGuardPlugin | None = None
    components: tuple[str, ...] = ()

    def close(self) -> None:
        """先关闭角色钩子，再关闭表层插件注册。

        两个 API 各自维护撤销账本；关闭顺序由依赖方向固定，不追踪组件安装顺序。
        """
        self.role_api.close()
        self.api.close()


_ALL_COMPONENTS = (
    "actions",
    "card_updates",
    "activation",
    "propagation",
    "audience",
    "memory",
    "causal",
    "priority",
    "edge_permissions",
    "effect_guard",
)

_STANDARD = {
    "actions",
    "card_updates",
    "activation",
    "propagation",
    "audience",
    "memory",
}
_PRESET_COMPONENTS: dict[str, set[str]] = {
    "minimal": set(),
    "standard": set(_STANDARD),
    "causal": _STANDARD | {"causal"},
    "full": _STANDARD | {"causal", "edge_permissions", "effect_guard"},
}


def validate_preset_overrides(overrides: dict[str, bool | None]) -> None:
    """拒绝未知组件覆盖，避免便捷装配静默吞掉拼写错误。"""
    unknown = set(overrides) - set(_ALL_COMPONENTS)
    if unknown:
        raise ValueError(f"未知预设组件: {sorted(unknown)[0]}")


def _resolve(preset: str, **overrides: bool | None) -> dict[str, bool]:
    """按预设解析开关；显式布尔值覆盖预设。"""
    if preset not in _PRESET_COMPONENTS:
        raise ValueError(f"未知预设: {preset}")
    enabled = _PRESET_COMPONENTS[preset]
    config = {name: name in enabled for name in _ALL_COMPONENTS}
    for key, value in overrides.items():
        if key not in config:
            raise ValueError(f"未知预设组件: {key}")
        if value is not None:
            config[key] = bool(value)
    return config


def install_preset(
    pipeline: "Pipeline",
    *,
    preset: str = "standard",
    memory_store: Any | None = None,
    memory_strategy: MemoryStrategy | None = None,
    actions: bool | None = None,
    card_updates: bool | None = None,
    activation: bool | None = None,
    propagation: bool | None = None,
    audience: bool | None = None,
    memory: bool | None = None,
    causal: bool | None = None,
    priority: bool | None = None,
    edge_permissions: bool | None = None,
    effect_guard: bool | None = None,
    channel_permissions: dict | None = None,
) -> PresetStack:
    """安装正交默认组合，权限组件必须使用显式通道表。

    standard/causal/full 只表达组件包含关系，priority 默认关闭且可与 causal 叠加；
    自定义 memory strategy 直接注册 contributor，默认路径才创建并暴露 MemoryStore。
    """
    config = _resolve(
        preset,
        actions=actions,
        card_updates=card_updates,
        activation=activation,
        propagation=propagation,
        audience=audience,
        memory=memory,
        causal=causal,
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
    if config["activation"]:
        install_activation(api)
        components.append("activation")

    routing_plugin = None
    if config["audience"] or config["edge_permissions"]:
        routing_plugin = ChannelRouting(
            permissions=(
                channel_permissions if config["edge_permissions"] else None
            ),
            audience=config["audience"],
            enforce_permissions=config["edge_permissions"],
        )
        routing_plugin.install(api)

    propagation_plugin = None
    if config["propagation"]:
        propagation_plugin = SpeechPropagation(
            on_turn_delivered=(
                routing_plugin.clear if routing_plugin is not None else None
            )
        )
        propagation_plugin.install(api)
        components.append("propagation")
    if config["causal"]:
        install_causal(api)
        components.append("causal")
    if config["priority"]:
        install_priority(api)
        components.append("priority")
    if config["audience"]:
        components.append("audience")
    if config["edge_permissions"]:
        components.append("edge_permissions")

    guard_plugin = None
    if config["effect_guard"]:
        guard_plugin = EffectGuardPlugin(permissions=channel_permissions)
        guard_plugin.install(api)
        components.append("effect_guard")

    role_api = pipeline.make_role_hooks_api()
    strategy: MemoryStrategy | None = None
    if config["memory"]:
        strategy = memory_strategy or pipeline.memory_strategy
        if strategy is None:
            strategy = install_memory(role_api, memory_store)
        else:
            role_api.register_contributor(strategy.contributor())
        pipeline.memory_strategy = strategy
        components.append("memory")
        store = strategy.store if isinstance(strategy, MemoryService) else None
    else:
        store = memory_store

    return PresetStack(
        api=api,
        role_api=role_api,
        memory=store,
        memory_strategy=strategy,
        routing=routing_plugin,
        propagation=propagation_plugin,
        effect_guard=guard_plugin,
        components=tuple(components),
    )
