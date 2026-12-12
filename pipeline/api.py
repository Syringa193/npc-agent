"""游戏/宿主公开合同面：只 re-export 下层已定义的对象，不复制类型。

真实定义仍在 conversation / role / inbound / outbound / interfaces；本模块提供
稳定的 pipeline 导入路径，让游戏与 Studio 不需要直接依赖 conversation 包。
插件作者仍可直接 import conversation 合同模块，两条消费者路径互不替代。
"""

from __future__ import annotations

from conversation.actions import (
    Action,
    ActionCodec,
    DataclassActionCodec,
    Emote,
    MoveTo,
    Say,
)
from conversation.plugins.api import PluginAPI
from conversation.role.hooks.api import RoleHookAPI
from conversation.role.protocols import (
    ContextContributor,
    ContextProtocol,
    ContextRolePort,
    ProviderProtocol,
    ResponseParser,
    ResultRouter,
    StoreProtocol,
    ToolGateway,
)
from conversation.role.types import (
    ContextBlock,
    ContextBuilt,
    ContextPlanItem,
    ContextPolicy,
    HistoryEntry,
    HistoryObservation,
    LLMRequest,
    LLMResponse,
    LLMStreamChunk,
    Message,
    ProviderCapabilities,
    Record,
    RoleCard,
    RoleHookContext,
    RolePatch,
    RoleUpdate,
    RoleUpdateError,
    RoleView,
    RoleViewOptions,
    RoleWritePolicy,
    RoleWriter,
    StabilityTier,
    ToolCall,
    ToolPolicy,
    ToolResult,
    TrustLevel,
    TurnToken,
    to_jsonable,
)
from conversation.types import (
    Activation,
    Effect,
    EffectCodec,
    EffectReceipt,
    EffectResult,
    EventStreamView,
    GameView,
    InspectionSnapshot,
    RecoveryReport,
    SlotState,
    TurnAbortOutcome,
    TurnResult,
)
from inbound.adapters import (
    AudienceResolver,
    BroadcastAdapter,
    EngineEvent,
    InputAdapter,
    direct_event,
    group_resolver,
)
from inbound.input_port import GameInputPort, WorldStatePort
from interfaces import ActionContext, BoundaryHooks, InterfaceAPI
from outbound.output_port import ActionResult, GameOutputPort, StreamingGameOutputPort
from pipeline.adapter import AdapterLifecycle, GameAdapter, GameStatePort
from pipeline.session import GameSession, InteractionResult, RoleChange

__all__ = [
    # 适配器与输入输出
    "ActionContext",
    "ActionResult",
    "AdapterLifecycle",
    "AudienceResolver",
    "BoundaryHooks",
    "BroadcastAdapter",
    "direct_event",
    "EngineEvent",
    "GameAdapter",
    "GameInputPort",
    "GameOutputPort",
    "GameStatePort",
    "group_resolver",
    "InputAdapter",
    "StreamingGameOutputPort",
    "WorldStatePort",
    # 会话门面
    "GameSession",
    "InteractionResult",
    "RoleChange",
    # 角色合同
    "ContextBlock",
    "ContextBuilt",
    "ContextPlanItem",
    "ContextPolicy",
    "ContextRolePort",
    "HistoryEntry",
    "HistoryObservation",
    "LLMRequest",
    "LLMResponse",
    "LLMStreamChunk",
    "Message",
    "ProviderCapabilities",
    "Record",
    "RoleCard",
    "RoleHookContext",
    "RolePatch",
    "RoleUpdate",
    "RoleUpdateError",
    "RoleView",
    "RoleViewOptions",
    "RoleWritePolicy",
    "RoleWriter",
    "StabilityTier",
    "ToolCall",
    "ToolPolicy",
    "ToolResult",
    "TrustLevel",
    "TurnToken",
    "to_jsonable",
    # 对话合同
    "Activation",
    "Effect",
    "EffectCodec",
    "EffectReceipt",
    "EffectResult",
    "EventStreamView",
    "GameView",
    "InspectionSnapshot",
    "RecoveryReport",
    "SlotState",
    "TurnAbortOutcome",
    "TurnResult",
    # 动作
    "Action",
    "ActionCodec",
    "DataclassActionCodec",
    "Emote",
    "MoveTo",
    "Say",
    # 能力协议
    "ContextContributor",
    "ContextProtocol",
    "ProviderProtocol",
    "ResponseParser",
    "ResultRouter",
    "StoreProtocol",
    "ToolGateway",
    # 插件 API
    "InterfaceAPI",
    "PluginAPI",
    "RoleHookAPI",
]
