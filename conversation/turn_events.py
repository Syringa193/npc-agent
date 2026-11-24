"""回合与节点观测事件：类型化事实流，供 UI/日志/插件订阅。

事件是对外只读事实，不参与控制；想改行为走闸门/策略接缝。运行期身份、
令牌和中止异常在 conversation/types.py，跨层结果在 conversation/types.py。

没有全局 flow/epoch/barrier 事件：因果顺序由插件组合实现与观测。
"""

from dataclasses import dataclass, field
from typing import ClassVar, get_args

from conversation.actions import Action
from conversation.types import ContextBlock
from conversation.types import Effect
from conversation.types import LLMResponse
from conversation.types import RoleResponse
from conversation.types import ToolCall, ToolResult
from conversation.types import TurnPhase, TurnResult


# ---------------------------------------------------------------------------
# 类型化事件。每个事件带稳定 name（总线按 name 路由），全部 frozen。
# 订阅方式：api.on_event(TurnCompleted, fn) 或 api.on_observe("turn_completed", fn)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TurnStarted:
    """一个回合开始执行。"""

    name: ClassVar[str] = "turn_started"
    role_id: str
    text: str
    intent_kind: str = "reply"
    turn_id: str = ""
    turn_seq: int = 0


@dataclass(frozen=True)
class ContextBuilt:
    """上下文组装完成。blocks 带 hash/字数，是观测前缀缓存命中的窗口。"""

    name: ClassVar[str] = "context_built"
    role_id: str
    blocks: tuple[ContextBlock, ...]
    message_count: int
    char_count: int


@dataclass(frozen=True)
class LLMResponseReceived:
    """模型返回了原始响应。"""

    name: ClassVar[str] = "llm_response_received"
    role_id: str
    response: LLMResponse


@dataclass(frozen=True)
class ResponseParsed:
    """解析 + after_parse 转换都完成后的最终响应（即将入历史/分发）。"""

    name: ClassVar[str] = "response_parsed"
    role_id: str
    response: RoleResponse


@dataclass(frozen=True)
class FallbackUsed:
    """降级台词被启用。reason: provider_error | provider_timeout | parse_error
    | tools_not_configured | tool_round_limit。"""

    name: ClassVar[str] = "fallback_used"
    role_id: str
    reason: str
    say: str


@dataclass(frozen=True)
class ActionExecuted:
    """一个中性动作已被输出层执行。"""

    name: ClassVar[str] = "action_executed"
    role_id: str
    action: Action
    turn_id: str = ""


@dataclass(frozen=True)
class ActionRejected:
    """by: gate（插件闸门否决）| game（游戏侧合理性检查拒绝）。"""

    name: ClassVar[str] = "action_rejected"
    role_id: str
    action: Action
    by: str
    turn_id: str = ""


@dataclass(frozen=True)
class TurnCompleted:
    """一个回合正常结束，载荷为完整结果。"""

    name: ClassVar[str] = "turn_completed"
    role_id: str
    result: TurnResult


@dataclass(frozen=True)
class TurnAborted:
    """phase 记录中止发生时所在的阶段。"""

    name: ClassVar[str] = "turn_aborted"
    role_id: str
    phase: TurnPhase
    turn_id: str = ""
    reason: str = "aborted"


@dataclass(frozen=True)
class TurnAdmitted:
    """启动准入对一个触发（effect）的裁决；trigger 统一是 Effect。"""

    name: ClassVar[str] = "turn_admitted"
    role_id: str
    trigger: Effect
    admitted: bool
    reason: str


@dataclass(frozen=True)
class EventDropped:
    """输入或效果被丢弃（未知目标、路由丢弃等），从未进入回合。"""

    name: ClassVar[str] = "event_dropped"
    role_id: str
    reason: str
    description: str = ""


@dataclass(frozen=True)
class TurnQueued:
    """回合进入全局等待队列。"""

    name: ClassVar[str] = "turn_queued"
    role_id: str
    turn_id: str
    intent_kind: str
    reason: str = ""


@dataclass(frozen=True)
class TurnCanceled:
    """仍在排队、尚未开始执行的回合被撤回。"""

    name: ClassVar[str] = "turn_canceled"
    role_id: str
    turn_id: str
    reason: str


@dataclass(frozen=True)
class OutputQueued:
    """输出已交给输出网关，等待交付（先完成先输出）。"""

    name: ClassVar[str] = "output_queued"
    output_id: str
    role_id: str
    turn_id: str
    turn_seq: int = 0


@dataclass(frozen=True)
class OutputDispatched:
    """输出正式交给游戏；之后只能补偿。"""

    name: ClassVar[str] = "output_dispatched"
    output_id: str
    role_id: str
    turn_id: str
    actions: tuple[Action, ...] = ()


@dataclass(frozen=True)
class OutputDispatchFailed:
    """单条输出交付失败（游戏侧异常）；其余输出照常交付。

    交付即最终结果，失败只能补偿：本事件是补偿的观测入口。
    """

    name: ClassVar[str] = "output_dispatch_failed"
    output_id: str
    role_id: str
    turn_id: str
    error: str = ""


@dataclass(frozen=True)
class OutputSkipped:
    """空输出（say=None 且无动作）跳过交付；区分沉默与被抑制。"""

    name: ClassVar[str] = "output_skipped"
    role_id: str
    turn_id: str = ""
    reason: str = "empty"


@dataclass(frozen=True)
class ToolInvoked:
    """agent 循环发起了一次工具调用。"""

    name: ClassVar[str] = "tool_invoked"
    role_id: str
    call: ToolCall
    turn_id: str = ""


@dataclass(frozen=True)
class ToolCompleted:
    """工具调用返回了结果。"""

    name: ClassVar[str] = "tool_completed"
    role_id: str
    call: ToolCall
    result: ToolResult
    turn_id: str = ""


@dataclass(frozen=True)
class ToolRejected:
    """工具调用被策略/次数/超时拒绝；不产生游戏输出。"""

    name: ClassVar[str] = "tool_rejected"
    role_id: str
    call: ToolCall
    reason: str
    turn_id: str = ""


@dataclass(frozen=True)
class EdgeChanged:
    """runtime 门面增删了一条边；config 由插件解释。"""

    name: ClassVar[str] = "edge_changed"
    source_id: str
    target_id: str
    config: dict | None = None
    reason: str = ""


@dataclass(frozen=True)
class RoleOpened:
    """角色运行时已创建。"""

    name: ClassVar[str] = "role_opened"
    role_id: str


@dataclass(frozen=True)
class RoleClosed:
    """角色运行时已移除并归档。"""

    name: ClassVar[str] = "role_closed"
    role_id: str
    reason: str = ""


@dataclass(frozen=True)
class CancelRequested:
    """游戏下达取消命令（因）；后果见 TurnCanceled/TurnAborted。"""

    name: ClassVar[str] = "cancel_requested"
    role_id: str
    reason: str = "canceled"


@dataclass(frozen=True)
class StateUpdated:
    """廉价路径 StateUpdate 已应用；keys 只记字段名，不记敏感值。"""

    name: ClassVar[str] = "state_updated"
    keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class HistoryCommitted:
    """提交点开始：回合结果已写入历史（此后只能补偿）。

    response 供传播/记忆插件读取；meta 是回合工作元数据（插件透传）。
    """

    name: ClassVar[str] = "history_committed"
    role_id: str
    turn_id: str = ""
    spoke: bool = True
    response: RoleResponse | None = None
    meta: dict = field(default_factory=dict)


@dataclass(frozen=True)
class EffectDelivered:
    """一条效果已投递到目标节点（路由前后皆可观测）。"""

    name: ClassVar[str] = "effect_delivered"
    source_id: str
    target_id: str
    kind: str
    turn_id: str = ""


@dataclass(frozen=True)
class EffectDropped:
    """路由中间件丢弃或目标不存在：效果未投递。"""

    name: ClassVar[str] = "effect_dropped"
    source_id: str
    target_id: str
    kind: str
    reason: str = ""


@dataclass(frozen=True)
class EffectApplied:
    """效果已由目标节点的 handler 执行；detail 由具体 kind 解释。"""

    name: ClassVar[str] = "effect_applied"
    effect: Effect
    turn_id: str = ""
    activate: bool = False
    detail: tuple[str, ...] = ()


@dataclass(frozen=True)
class EffectRejected:
    """效果被目标拒绝（未知 kind / 权限 / 校验失败）。"""

    name: ClassVar[str] = "effect_rejected"
    effect: Effect
    reason: str
    turn_id: str = ""


@dataclass(frozen=True)
class ObservationRecorded:
    """一条感知观察已写入节点历史（不开回合也会记录）。"""

    name: ClassVar[str] = "observation_recorded"
    role_id: str
    event_kind: str
    source_id: str = ""


@dataclass(frozen=True)
class TurnMetrics:
    """一个回合的观测指标：阶段耗时、上下文规模、provider 用量。"""

    name: ClassVar[str] = "turn_metrics"
    role_id: str
    intent_kind: str
    timings_ms: dict[str, float] = field(default_factory=dict)
    prompt_chars: int = 0
    block_count: int = 0
    usage: dict = field(default_factory=dict)
    spoke: bool = True
    turn_id: str = ""


@dataclass(frozen=True)
class CompensationNeeded:
    """不可撤回事实，需要游戏/插件补偿（核心只发事实，不补偿）。

    kind: output_failed（交付失败）| close_postcommit（提交中关闭角色）
    | tool_side_effect（带副作用的工具所在回合被中止）。
    """

    name: ClassVar[str] = "compensation_needed"
    role_id: str
    kind: str
    turn_id: str = ""
    reason: str = ""
    payload: dict = field(default_factory=dict)


TurnEvent = (
    TurnStarted
    | ContextBuilt
    | LLMResponseReceived
    | ResponseParsed
    | FallbackUsed
    | ActionExecuted
    | ActionRejected
    | TurnCompleted
    | TurnAborted
    | TurnAdmitted
    | EventDropped
    | TurnQueued
    | TurnCanceled
    | OutputQueued
    | OutputDispatched
    | OutputDispatchFailed
    | OutputSkipped
    | ToolInvoked
    | ToolCompleted
    | ToolRejected
    | EdgeChanged
    | RoleOpened
    | RoleClosed
    | CancelRequested
    | StateUpdated
    | HistoryCommitted
    | EffectDelivered
    | EffectDropped
    | EffectApplied
    | EffectRejected
    | ObservationRecorded
    | TurnMetrics
    | CompensationNeeded
)

# 观测/日志侧统一订阅这张表，避免每加一个事件就改一遍扫描代码
TURN_EVENTS = get_args(TurnEvent)
