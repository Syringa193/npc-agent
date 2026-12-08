"""测试共享夹具：内容资产、假引擎、事件日志、场景装配与角色卡工厂。"""

from .fakes import (
    NumberedProvider,
    RoleTurnHost,
    ToolThenSpeechProvider,
    perceive_trigger,
    suspended_turn,
)
from .roles import make_card

__all__ = [
    "NumberedProvider",
    "RoleTurnHost",
    "ToolThenSpeechProvider",
    "make_card",
    "perceive_trigger",
    "suspended_turn",
]
