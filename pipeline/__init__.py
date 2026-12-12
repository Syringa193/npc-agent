"""系统组合根与游戏接入 SDK：合同导出、装配、预设、插件与对话 runtime。

GameSession 是游戏默认入口，Pipeline 是高级组合根；宿主只 import 本包即可
拿到适配器端口、稳定合同、默认实现工厂与事件目录，不需要进入 conversation。
"""

from conversation import turn_events as events

from .api import *
from .api import __all__ as _API_ALL
from .assembly import build_game_session
from .channels import ChannelPlan, apply_channel_plan
from .core import Pipeline
from .factories import (
    ContextSourceSet,
    build_context_builder,
    build_context_sources,
    build_openai_provider,
    open_record_store,
)
from .loader import LoadedPlugin, PluginLoader, PluginManifest
from .presets import PresetStack, install_preset
from .recovery import ActionRecoveryCoordinator, ActionRecoveryResult

__all__ = [
    *_API_ALL,
    "ActionRecoveryCoordinator",
    "ActionRecoveryResult",
    "ChannelPlan",
    "ContextSourceSet",
    "build_context_builder",
    "build_context_sources",
    "build_game_session",
    "build_openai_provider",
    "events",
    "install_preset",
    "LoadedPlugin",
    "open_record_store",
    "Pipeline",
    "PluginLoader",
    "PluginManifest",
    "PresetStack",
    "apply_channel_plan",
]
