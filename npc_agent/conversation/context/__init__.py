"""上下文组装子块。"""

from .builder import ContextBuilder, ContextContributor
from .contributors import (
    CharacterPersona,
    GameStateSnapshot,
    History,
    SystemInstructions,
    WorldLore,
    default_contributors,
)

__all__ = [
    "ContextBuilder", "ContextContributor",
    "SystemInstructions", "WorldLore", "CharacterPersona",
    "History", "GameStateSnapshot", "default_contributors",
]