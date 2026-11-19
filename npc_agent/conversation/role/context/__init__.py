"""上下文组装子块：组装器与内置来源；contributor 契约在 role/types.py。"""

from .builder import ContextBuilder
from .trigger import render_trigger
from .contributors import (
    DialogueHistory,
    GameView,
    RoleGoals,
    RolePersona,
    RoleSecrets,
    SystemInstructions,
    WorldLore,
    default_contributors,
)

__all__ = [
    "ContextBuilder",
    "DialogueHistory",
    "GameView",
    "RoleGoals",
    "RolePersona",
    "RoleSecrets",
    "SystemInstructions",
    "WorldLore",
    "default_contributors",
    "render_trigger",
]