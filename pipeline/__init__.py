"""系统组合根与游戏接入门面：装配适配器、预设、插件和对话 runtime。

Pipeline 负责共享能力装配与薄转发，GameSession 面向游戏隐藏其内部结构；
两者不解释剧情、世界真相或消息去重语义。
"""

from .adapter import AdapterLifecycle, GameAdapter, GameStatePort
from .assembly import build_game_session
from .channels import ChannelPlan, apply_channel_plan
from .core import Pipeline
from .loader import LoadedPlugin, PluginLoader, PluginManifest
from .presets import PresetStack, install_preset
from .recovery import ActionRecoveryCoordinator, ActionRecoveryResult
from .session import GameSession
from .types import InteractionResult, RoleChange

__all__ = [
    "ActionRecoveryCoordinator",
    "ActionRecoveryResult",
    "AdapterLifecycle",
    "ChannelPlan",
    "GameAdapter",
    "GameSession",
    "GameStatePort",
    "InteractionResult",
    "LoadedPlugin",
    "Pipeline",
    "PluginLoader",
    "PluginManifest",
    "PresetStack",
    "RoleChange",
    "apply_channel_plan",
    "build_game_session",
    "install_preset",
]
