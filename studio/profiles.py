"""Studio 的策略模板：把常用组合变成可解释的项目选项。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ProfileDefinition:
    """一个策略模板的标签、说明和预设覆盖。"""

    name: str
    label: str
    description: str
    preset: str
    overrides: tuple[tuple[str, bool], ...] = ()
    speech_only: bool = False

    def override_dict(self) -> dict[str, bool]:
        """返回可直接传给 install_preset 的覆盖值。"""
        return dict(self.overrides)


PROFILES = {
    "speech": ProfileDefinition(
        name="speech",
        label="纯说话 / 互动叙事",
        description="只开放文本回应，关闭动作、传播和工具，适合小说与角色对话。",
        preset="minimal",
        overrides=(
            ("actions", False),
            ("card_updates", False),
            ("activation", True),
            ("propagation", False),
            ("audience", False),
            ("memory", False),
            ("causal", False),
            ("priority", False),
            ("edge_permissions", False),
            ("effect_guard", False),
        ),
        speech_only=True,
    ),
    "reactive": ProfileDefinition(
        name="reactive",
        label="反应式 NPC",
        description="标准默认栈：感知、激活、传播、受众过滤与记忆。",
        preset="standard",
    ),
    "causal": ProfileDefinition(
        name="causal",
        label="因果对话",
        description="在反应式 NPC 上增加因果依赖与就绪调度。",
        preset="causal",
    ),
    "full": ProfileDefinition(
        name="full",
        label="完整权限栈",
        description="包含通道权限和模型效果约束，适合多角色复杂场景。",
        preset="full",
    ),
}


def get_profile(name: str) -> ProfileDefinition:
    """按名称取得策略模板。"""
    try:
        return PROFILES[name]
    except KeyError as exc:
        raise ValueError(f"未知策略模板: {name}") from exc


def profile_catalog() -> list[dict]:
    """返回 UI 可消费的策略模板目录。"""
    return [
        {
            "name": profile.name,
            "label": profile.label,
            "description": profile.description,
            "preset": profile.preset,
            "speech_only": profile.speech_only,
        }
        for profile in PROFILES.values()
    ]
