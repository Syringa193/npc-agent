"""层间共享：中性契约 + 观测事件 + 钩子总线。

这里只放跨层交流的信息定义和横切设施，不依赖任何具体层。
依赖方向恒为：inbound/conversation/outbound -> shared，绝不反向。
"""

from .start_mode import StartMode, parse_start_mode
from .actions import (
    DEFAULT_ACTION_TYPES,
    Action,
    ActionRegistry,
    Emote,
    MoveTo,
    Say,
    default_action_registry,
)
from .context_block import ContextBlock, StabilityTier
from .internal_effect import InternalEffect
from .hook_bus import HookBus
from .inputs import (
    DespawnRole,
    EventKind,
    InboundEvent,
    Interrupt,
    PatchRole,
    PerceivedEvent,
    SetStartMode,
    StateUpdate,
    UpdateEdge,
)
from .intent import (
    INITIATE,
    PRIORITY_FORCED,
    PRIORITY_INITIATE,
    PRIORITY_PROPAGATED,
    PRIORITY_REPLY,
    REACT,
    REPLY,
    URGENCY_ABORT,
    URGENCY_BARRIER,
    URGENCY_QUEUE,
    URGENCY_STEER,
    WHEN_BUSY_DROP,
    WHEN_BUSY_WAIT,
    TurnIntent,
)
from .llm_messages import LLMRequest, LLMResponse, Message
from .output_sink import OutputSink
from .response import RoleResponse, ResponseParseError, parse_response, schema_hint
from .tool_contracts import (
    ToolCall,
    ToolCallContext,
    ToolExchange,
    ToolGateway,
    ToolResult,
)

__all__ = [
    "Action",
    "Say",
    "Emote",
    "MoveTo",
    "ActionRegistry",
    "DEFAULT_ACTION_TYPES",
    "default_action_registry",
    "RoleResponse",
    "ResponseParseError",
    "parse_response",
    "schema_hint",
    "ContextBlock",
    "StabilityTier",
    "StartMode",
    "parse_start_mode",
    "DespawnRole",
    "EventKind",
    "InboundEvent",
    "Interrupt",
    "PatchRole",
    "PerceivedEvent",
    "SetStartMode",
    "StateUpdate",
    "UpdateEdge",
    "InternalEffect",
    "TurnIntent",
    "REPLY",
    "REACT",
    "INITIATE",
    "PRIORITY_REPLY",
    "PRIORITY_FORCED",
    "PRIORITY_PROPAGATED",
    "URGENCY_ABORT",
    "URGENCY_STEER",
    "URGENCY_QUEUE",
    "URGENCY_BARRIER",
    "WHEN_BUSY_WAIT",
    "WHEN_BUSY_DROP",
    "Message",
    "LLMRequest",
    "LLMResponse",
    "HookBus",
    "OutputSink",
    "ToolCall",
    "ToolCallContext",
    "ToolExchange",
    "ToolResult",
    "ToolGateway",
]