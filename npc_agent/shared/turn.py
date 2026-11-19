"""回合契约：状态机 + 类型化事件流 + 回合结果（横切观测面）。

借鉴 pi 的两条经验：
1. 事件流是唯一的观测面——UI/日志/插件都订阅事件，不伸手进循环内部；
2. 事件是"已发生的事实"（只读、observe），想改内容必须走 transform/gate
   修改点，两类通道不混用。

状态机（观测子阶段存在 RoleRuntime.phase 上，同一角色运行时串行所以无竞争；
调度权威是 ActivationState 三态 IDLE/QUEUED/SPEAKING，见
runtime/role_state.py）：

    IDLE -> QUEUED -> BUILDING_CONTEXT -> REQUESTING_LLM -> PARSING -> READY
         -> DISPATCHING -> COMPLETED
      任意阶段 -> ABORTED（协作中止/取消）；入口闸门否决不会开启阶段

READY 是"已生成、尚未提交"的窗口：这里丢弃回合没有游戏副作用；
DISPATCHING 是提交点：一旦开始执行动作，就只能补偿，不能撤回。
降级不是状态：LLM 失败/输出不合法时发 FallbackUsed 事件，回合照常走完
（游戏对话不能卡死），终态仍是 COMPLETED。
"""

from dataclasses import dataclass, field
from enum import Enum
from typing import ClassVar, get_args

from npc_agent.shared.actions import Action
from npc_agent.shared.response import RoleResponse
from npc_agent.shared.context_block import ContextBlock
from npc_agent.shared.internal_effect import InternalEffect
from npc_agent.shared.inputs import PerceivedEvent
from npc_agent.shared.intent import TurnIntent
from npc_agent.shared.llm_messages import LLMResponse
from npc_agent.shared.tool_contracts import ToolCall, ToolResult


class TurnPhase(Enum):
    """一个对话回合的阶段。粗粒度观测用，不追求覆盖每条语句。"""

    IDLE = "idle"                          # 尚未开始过回合
    QUEUED = "queued"                      # 在角色队列里等待
    BUILDING_CONTEXT = "building_context"  # 组装上下文
    REQUESTING_LLM = "requesting_llm"      # 等待 LLM 响应
    PARSING = "parsing"                    # 清洗 + 解析 + 结果转换
    READY = "ready"                        # 已生成，尚未提交给游戏
    DISPATCHING = "dispatching"            # 提交点：入历史、分发动作、存档
    COMPLETED = "completed"                # 终态：正常结束（含降级）
    ABORTED = "aborted"                    # 终态：被中止，未入历史未分发


class TurnAbortedError(Exception):
    """协作中止：role_runtime.request_abort() 置位或令牌过期后，循环在阶段边界抛出。

    硬打断（立刻中断进行中的 LLM 请求）用 asyncio 任务取消，
    运行时调度器捕获 CancelledError 后同样走 ABORTED 终态。
    """

    def __init__(
        self,
        message: str = "",
        reason: str = "aborted",
        phase: TurnPhase | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.phase = phase


@dataclass(frozen=True)
class TurnToken:
    """一个回合的身份。

    turn_seq 是全局回合序号；activation 是 runtime 分配给该角色的激活版本，
    变化表示它已被更新的触发取代；cascade_id 标识外部输入级联。
    """

    turn_id: str
    role_id: str
    turn_seq: int
    activation: int
    cascade_id: int = 0


@dataclass
class TurnResult:
    """一个对话回合的结果，也是 TurnCompleted 事件的载荷。

    spoke=False 表示本回合角色选择沉默（say 为空）；不写 assistant 历史，
    但直接对话仍保留触发它的 user 消息，已经执行的动作仍在 executed 里。
    """

    role_id: str
    response: RoleResponse
    executed: list[Action]
    blocks: list[ContextBlock]
    intent: TurnIntent | None = None
    spoke: bool = True
    metrics: dict = field(default_factory=dict)
    turn_id: str = ""
    turn_seq: int = 0
    effects: list[InternalEffect] = field(default_factory=list)


# ---------------------------------------------------------------------------
# 类型化事件。每个事件带稳定 name（总线按 name 路由），全部 frozen。
# 订阅方式：hooks.on_event(TurnCompleted, fn) 或 hooks.on_observe("turn_completed", fn)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TurnStarted:
    name: ClassVar[str] = "turn_started"
    role_id: str
    text: str
    intent_kind: str = "reply"
    turn_id: str = ""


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
class TurnVetoed:
    name: ClassVar[str] = "turn_vetoed"
    role_id: str
    text: str


@dataclass(frozen=True)
class TurnAdmitted:
    """启动准入对一个触发（感知事件或直接对话 trigger）的裁决。

    reason 是"为什么"的稳定短标签；trigger 统一是 PerceivedEvent。
    """

    name: ClassVar[str] = "turn_admitted"
    role_id: str
    trigger: PerceivedEvent
    admitted: bool
    reason: str
    priority: int = 0


@dataclass(frozen=True)
class EventDropped:
    """环境事件在调度层被丢弃（角色忙、全局预算满等），从未进入回合。"""

    name: ClassVar[str] = "event_dropped"
    role_id: str
    reason: str
    description: str = ""


@dataclass(frozen=True)
class TurnQueued:
    """回合进入角色队列，正在等待前一个回合或更高优先级。"""

    name: ClassVar[str] = "turn_queued"
    role_id: str
    turn_id: str
    intent_kind: str
    priority: int
    reason: str = ""


@dataclass(frozen=True)
class TurnCanceled:
    """排队或已生成但未提交的回合被撤回；phase 是撤回发生的位置。"""

    name: ClassVar[str] = "turn_canceled"
    role_id: str
    turn_id: str
    phase: TurnPhase
    reason: str


@dataclass(frozen=True)
class OutputQueued:
    """输出已交给输出节点，等待交付（先完成先输出，流式就绪）。"""

    name: ClassVar[str] = "output_queued"
    output_id: str
    role_id: str
    turn_id: str
    cascade_id: int = 0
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
class WavefrontPropagated:
    """一个节点提交话语后，沿边把消息投递给下游节点。

    这是波前图传播的观测面：source 说完 → target 信箱收到一条消息。
    投递只发生在提交后；沉默不传播。是否激活由目标节点效果决定。
    """

    name: ClassVar[str] = "wavefront_propagated"
    source_id: str
    target_id: str
    text: str
    turn_id: str = ""
    cascade_id: int = 0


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
class ToolInvoked:
    name: ClassVar[str] = "tool_invoked"
    role_id: str
    call: ToolCall
    turn_id: str = ""


@dataclass(frozen=True)
class ToolCompleted:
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
class StartModeChanged:
    """游戏修改了角色的启动模式（off/auto/forced）。"""

    name: ClassVar[str] = "start_mode_changed"
    role_id: str
    mode: str
    reason: str = ""


@dataclass(frozen=True)
class EdgeChanged:
    """控制面增删了一条消息边（UpdateEdge 的观测面）；config 由插件解释。"""

    name: ClassVar[str] = "edge_changed"
    source_id: str
    target_id: str
    config: dict | None = None
    reason: str = ""


@dataclass(frozen=True)
class RoleSpawned:
    name: ClassVar[str] = "role_spawned"
    role_id: str


@dataclass(frozen=True)
class RoleDespawned:
    name: ClassVar[str] = "role_despawned"
    role_id: str
    reason: str = ""


@dataclass(frozen=True)
class InternalEffectApplied:
    """会话层内部效果已应用；这类效果不会进入 GameOutputPort。"""

    name: ClassVar[str] = "internal_effect_applied"
    effect: InternalEffect
    turn_id: str = ""


@dataclass(frozen=True)
class InternalEffectRejected:
    """内部效果被权限/目标/范围校验拒绝；普通输出不受影响。"""

    name: ClassVar[str] = "internal_effect_rejected"
    effect: InternalEffect
    reason: str
    turn_id: str = ""


@dataclass(frozen=True)
class CascadeOpened:
    """一个外部输入级联开启：插件可在此应用上个级联留下的延迟效果。"""

    name: ClassVar[str] = "cascade_opened"
    cascade_id: int = 0


@dataclass(frozen=True)
class TurnMetrics:
    """一个回合的观测指标：阶段耗时、上下文规模、provider 用量。

    usage 直接来自 provider（含 prompt/completion tokens 与缓存命中信息）；
    timings_ms 含 context/queue/llm/dispatch/total，以及循环内部的 request/parse。
    """

    name: ClassVar[str] = "turn_metrics"
    role_id: str
    intent_kind: str
    timings_ms: dict[str, float] = field(default_factory=dict)
    prompt_chars: int = 0
    block_count: int = 0
    usage: dict = field(default_factory=dict)
    spoke: bool = True
    turn_id: str = ""


# ---------------------------------------------------------------------------
# 流程因果链事件（P0）：补齐信号入口/时间/准入/提交/输出上"看不见"的环节。
# 全部 frozen、带稳定 name；加入 TurnEvent 联合后 JsonlEventLog 自动覆盖。
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RolePatched:
    """控制面 patch 了角色卡；fields 是实际生效的字段名（未知键已忽略）。"""

    name: ClassVar[str] = "role_patched"
    role_id: str
    fields: tuple[str, ...] = ()
    reason: str = ""


@dataclass(frozen=True)
class InterruptRequested:
    """游戏下达打断命令（因）；后果见 TurnCanceled/TurnAborted。"""

    name: ClassVar[str] = "interrupt_requested"
    role_id: str
    reason: str = "interrupted"


@dataclass(frozen=True)
class StateUpdated:
    """廉价路径 StateUpdate 已应用；keys 只记字段名，不记敏感值。"""

    name: ClassVar[str] = "state_updated"
    keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class BatchReceived:
    """收到一个外部批次；data/control 分别是数据面与控制面信号数。"""

    name: ClassVar[str] = "batch_received"
    size: int
    data_count: int
    control_count: int


@dataclass(frozen=True)
class PlanBuilt:
    """一个 epoch 的执行计划生成；targets 是本批直接投递的目标角色。"""

    name: ClassVar[str] = "plan_built"
    epoch: int
    cascade_id: int
    targets: tuple[str, ...] = ()


@dataclass(frozen=True)
class WaveStarted:
    """传播波推进，epoch 递增。"""

    name: ClassVar[str] = "wave_started"
    epoch: int
    waves: int
    cascade_id: int = 0


@dataclass(frozen=True)
class EpochSettled:
    """一个外部批次收敛到 settle；waves 是本批传播波数。"""

    name: ClassVar[str] = "epoch_settled"
    epoch: int
    cascade_id: int = 0
    waves: int = 0


@dataclass(frozen=True)
class MessageReceived:
    """外部 inbound 事件进入角色准入（角色间传播见 WavefrontPropagated）。"""

    name: ClassVar[str] = "message_received"
    role_id: str
    source_id: str
    kind: str
    activate: bool = False


@dataclass(frozen=True)
class InboxConsumed:
    """激活循环消费信箱并合并成一个回合意图。"""

    name: ClassVar[str] = "inbox_consumed"
    role_id: str
    count: int
    intent_kind: str = ""


@dataclass(frozen=True)
class TurnSteered:
    """提交前被新输入取代，保留调度许可换意图（原地重载的因）。"""

    name: ClassVar[str] = "turn_steered"
    role_id: str
    turn_id: str = ""
    reason: str = "steered"


@dataclass(frozen=True)
class TurnReloaded:
    """原地重载实际发生：旧内层任务被断，新令牌新意图重跑。"""

    name: ClassVar[str] = "turn_reloaded"
    role_id: str
    turn_id: str = ""


@dataclass(frozen=True)
class HistoryCommitted:
    """提交点开始：回合结果已写入历史（此后只能补偿）。"""

    name: ClassVar[str] = "history_committed"
    role_id: str
    turn_id: str = ""
    spoke: bool = True


@dataclass(frozen=True)
class MessageRouted:
    """route middleware 改写了一条传播消息（仍投递）。"""

    name: ClassVar[str] = "message_routed"
    source_id: str
    target_id: str
    turn_id: str = ""


@dataclass(frozen=True)
class MessageDroppedByRoute:
    """route middleware 丢弃了一条传播消息（未投递）。"""

    name: ClassVar[str] = "message_dropped_by_route"
    source_id: str
    target_id: str
    turn_id: str = ""


@dataclass(frozen=True)
class OutputSkipped:
    """空输出（say=None 且无动作）跳过交付；区分沉默与被抑制。"""

    name: ClassVar[str] = "output_skipped"
    role_id: str
    turn_id: str = ""
    reason: str = "empty"


@dataclass(frozen=True)
class TargetsReconciled:
    """改边/收权后对账：这些目标的在途回合与信箱被清理。"""

    name: ClassVar[str] = "targets_reconciled"
    target_ids: tuple[str, ...] = ()
    reason: str = ""


@dataclass(frozen=True)
class CompensationNeeded:
    """提交后发生不可撤回事实，需要游戏/插件补偿（核心只发事实，不补偿）。

    kind: output_failed（交付失败）| despawn_postcommit（提交中移除角色）
    | tool_side_effect（带副作用的工具所在回合被中止）。订阅本事件即可补偿；
    这是跨层统一的补偿观测入口（role/runtime 层都可发）。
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
    | TurnVetoed
    | TurnAdmitted
    | EventDropped
    | TurnQueued
    | TurnCanceled
    | OutputQueued
    | OutputDispatched
    | WavefrontPropagated
    | OutputDispatchFailed
    | ToolInvoked
    | ToolCompleted
    | ToolRejected
    | StartModeChanged
    | EdgeChanged
    | RoleSpawned
    | RoleDespawned
    | InternalEffectApplied
    | InternalEffectRejected
    | CascadeOpened
    | TurnMetrics
    | RolePatched
    | InterruptRequested
    | StateUpdated
    | BatchReceived
    | PlanBuilt
    | WaveStarted
    | EpochSettled
    | MessageReceived
    | InboxConsumed
    | TurnSteered
    | TurnReloaded
    | HistoryCommitted
    | MessageRouted
    | MessageDroppedByRoute
    | OutputSkipped
    | TargetsReconciled
    | CompensationNeeded
)

# 观测/日志侧统一订阅这张表，避免每加一个事件就改一遍扫描代码
TURN_EVENTS = get_args(TurnEvent)
