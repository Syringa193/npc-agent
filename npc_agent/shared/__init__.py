"""层间共享：中性契约 + 观测事件 + 钩子总线。

这里只放跨层交流的信息定义和横切设施，不依赖任何具体层。
依赖方向恒为：inbound/conversation/outbound -> shared，绝不反向。
"""

from .actions import (
    LLM_ACTION_TYPES,
    Action,
    Emote,
    MoveTo,
    NpcResponse,
    ResponseParseError,
    Say,
    parse_response,
    schema_hint,
)
from .context import ContextBlock, StabilityTier
from .events import InboundEvent, PlayerSpoke, StateUpdate
from .hooks import HookBus
from .messages import LLMRequest, LLMResponse, Message

__all__ = [
    "Action", "Say", "Emote", "MoveTo", "NpcResponse",
    "ResponseParseError", "parse_response", "schema_hint", "LLM_ACTION_TYPES",
    "ContextBlock", "StabilityTier",
    "InboundEvent", "PlayerSpoke", "StateUpdate",
    "Message", "LLMRequest", "LLMResponse", "HookBus",
]