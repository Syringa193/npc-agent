"""上下文组装子块：组装器与内置来源；contributor 契约在 role/types.py。"""

from conversation.role.types import ContextPolicy

from .builder import ContextBuilder
from .contributors import (
    DialogueHistory,
    GameStateContributor,
    RoleGoals,
    RolePersona,
    RoleSecrets,
    SystemInstructions,
    WorldLore,
    default_contributors,
)
from .trigger import render_trigger

__all__ = [
    "ContextBuilder",
    "ContextPolicy",
    "DialogueHistory",
    "GameStateContributor",
    "RoleGoals",
    "RolePersona",
    "RoleSecrets",
    "SystemInstructions",
    "WorldLore",
    "default_contributors",
    "render_trigger",
]
