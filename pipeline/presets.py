"""可替换预设：把正交默认组件组装成 minimal/standard/causal/full。

预设只通过 runtime 安装组件，不直接持有 graph/activation/scheduler 实现，也不
隐式建图。拓扑与权限由游戏通过 ChannelPlan + update_edge 显式提供；传播、路由
（受众/通道权限）与调度策略分别安装，因果与优先级可独立组合并同时启用。
权限组件必须显式接收 channel_permissions。默认实现位于
runtime/graph/scheduler/actions/effects，不在 plugins/defaults。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from conversation.actions import install_actions
from conversation.effects import EffectGuardPlugin, install_card_updates
from conversation.plugins.api import PluginAPI
from conversation.role.hooks.api import RoleHookAPI

if TYPE_CHECKING:
    from pipeline.core import Pipeline


@dataclass
class PresetStack:
    """预设装配句柄，拥有表层 API 与角色钩子 API。

    close 先关闭角色钩子再关闭表层 API，不按安装逆序。
    """

    api: PluginAPI
    role_api: RoleHookAPI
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


def validate_preset(
    preset: str | None,
    overrides: dict[str, bool | None],
    channel_permissions: dict | None,
) -> None:
    """在装配任何资源前校验预设名、组件覆盖与权限前置条件。

    preset=None 表示完全显式装配，不接受组件覆盖；否则解析组件开关，并要求
    权限组件显式提供 channel_permissions。便捷装配必须在创建 Pipeline 前调用，
    避免配置错误在 install_preset 阶段才失败、留下无人关闭的半装配资源。
    """
    if preset is None:
        validate_preset_overrides(overrides)
        supplied = [
            name for name, value in overrides.items() if value is not None
        ]
        if supplied:
            raise ValueError(
                f"preset=None 时不接受组件覆盖: {supplied[0]}"
            )
        return
    config = _resolve(preset, **overrides)
    needs_permissions = config["edge_permissions"] or config["effect_guard"]
    if needs_permissions and not isinstance(channel_permissions, dict):
        raise ValueError("启用权限组件时必须显式提供 channel_permissions")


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
    actions: bool | None = None,
    card_updates: bool | None = None,
    activation: bool | None = None,
    propagation: bool | None = None,
    audience: bool | None = None,
    causal: bool | None = None,
    priority: bool | None = None,
    edge_permissions: bool | None = None,
    effect_guard: bool | None = None,
    channel_permissions: dict | None = None,
) -> PresetStack:
    """安装正交默认组合，权限组件必须使用显式通道表。

    standard/causal/full 只表达组件包含关系，priority 默认关闭且可与 causal 叠加。
    记忆等业务能力由开发者通过 `register_context_source` 或 role hooks 注入，
    不进入默认预设。
    """
    config = _resolve(
        preset,
        actions=actions,
        card_updates=card_updates,
        activation=activation,
        propagation=propagation,
        audience=audience,
        causal=causal,
        priority=priority,
        edge_permissions=edge_permissions,
        effect_guard=effect_guard,
    )
    needs_permissions = config["edge_permissions"] or config["effect_guard"]
    if needs_permissions and not isinstance(channel_permissions, dict):
        raise ValueError("启用权限组件时必须显式提供 channel_permissions")

    api = pipeline.make_api()
    components: list[str] = []
    try:
        if config["actions"]:
            install_actions(api)
            components.append("actions")
        if config["card_updates"]:
            install_card_updates(api)
            components.append("card_updates")
        if config["activation"]:
            pipeline.runtime.install_activation(api)
            components.append("activation")

        if (
            config["audience"]
            or config["edge_permissions"]
            or config["propagation"]
        ):
            pipeline.runtime.install_graph(
                api,
                permissions=(
                    channel_permissions if config["edge_permissions"] else None
                ),
                audience=config["audience"],
                enforce_permissions=config["edge_permissions"],
                propagation=config["propagation"],
            )
        if config["propagation"]:
            components.append("propagation")
        if config["causal"]:
            pipeline.runtime.install_causal(api)
            components.append("causal")
        if config["priority"]:
            pipeline.runtime.install_priority(api)
            components.append("priority")
        if config["audience"]:
            components.append("audience")
        if config["edge_permissions"]:
            components.append("edge_permissions")

        if config["effect_guard"]:
            EffectGuardPlugin(permissions=channel_permissions).install(api)
            components.append("effect_guard")

        role_api = pipeline.make_role_hooks_api()
    except Exception:
        api.close()
        raise
    return PresetStack(
        api=api,
        role_api=role_api,
        components=tuple(components),
    )
