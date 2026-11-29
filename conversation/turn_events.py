"""回合与节点观测事件：类型化事实流，供 UI/日志/插件订阅。

事件是对外只读事实，不参与控制；想改行为走闸门/策略接缝。role 自产事件
（TurnStarted / ContextBuilt / Tool* 等）定义在 `conversation/role/types.py`，
这里汇入统一联合；runtime 事件与跨层结果仍在 conversation。

没有全局 flow/epoch/barrier 事件：因果顺序由插件组合实现与观测。frozen 只冻结
属性绑定，嵌套载荷仍需深拷贝，观察者不能借事件改写活角色或已提交输出。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, ClassVar, get_args

from conversation.actions import Action
from conversation.role.types import (
    ContextBuilt,
    FallbackUsed,
    LLMResponseReceived,
    ToolCompleted,
    ToolInvoked,
    ToolRejected,
    TurnPhase,
    TurnStarted,
)
from conversation.types import Effect, GameResponse, TurnResult

if TYPE_CHECKING:
    from conversation.role.types import RolePatch


# 类型化事件均带稳定 name 且 frozen，可按类型或名称订阅。


@dataclass(frozen=True)
class ResponseParsed:
    """Runtime 已解析动作与效果，最终游戏输出尚未提交或交付。"""

    name: ClassVar[str] = "response_parsed"
    role_id: str
    turn_id: str
    response: GameResponse
    effects: tuple[Effect, ...] = ()


@dataclass(frozen=True)
class ActionExecuted:
    """一个中性动作已被输出层执行。"""

    name: ClassVar[str] = "action_executed"
    role_id: str
    turn_id: str
    action: Action
    handle: str | None = None
    data: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ActionRejected:
    """by: gate（插件闸门否决）| game（游戏侧合理性检查拒绝）；reason 保留原因。"""

    name: ClassVar[str] = "action_rejected"
    role_id: str
    turn_id: str
    action: Action
    by: str
    reason: str = ""


@dataclass(frozen=True)
class TurnCompleted:
    """一个回合正常结束，载荷为完整结果与触发上下文。"""

    name: ClassVar[str] = "turn_completed"
    role_id: str
    result: TurnResult
    trigger: Effect

    @property
    def turn_id(self) -> str:
        """返回本回合标识，兼容按 turn_id 清理的订阅方。"""
        return self.result.turn_id


@dataclass(frozen=True)
class TurnAborted:
    """phase 记录中止发生时所在的阶段。"""

    name: ClassVar[str] = "turn_aborted"
    role_id: str
    turn_id: str
    phase: TurnPhase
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
class TicketQueued:
    """准入票进入全局等待队列；此时还没有 Turn。"""

    name: ClassVar[str] = "ticket_queued"
    role_id: str
    ticket_id: str
    reason: str = ""


@dataclass(frozen=True)
class TicketCanceled:
    """尚未叫号的准入票被撤回；从未产生 Turn。"""

    name: ClassVar[str] = "ticket_canceled"
    role_id: str
    ticket_id: str
    reason: str


@dataclass(frozen=True)
class ActivationDeferred:
    """一次激活被暂缓为角色级 pending：当前工作不被打断。"""

    name: ClassVar[str] = "activation_deferred"
    role_id: str
    trigger: Effect
    reason: str = ""
    required: bool = False


@dataclass(frozen=True)
class ActivationMerged:
    """可选 pending 在当前回合已经看到该观察后被合并，不再另开回合。"""

    name: ClassVar[str] = "activation_merged"
    role_id: str
    trigger: Effect
    reason: str = "knowledge_seen"


@dataclass(frozen=True)
class ActivationDropped:
    """pending 被更新的意图、取消或关闭取代；它从未出票。"""

    name: ClassVar[str] = "activation_dropped"
    role_id: str
    trigger: Effect
    reason: str = "superseded"


@dataclass(frozen=True)
class TurnSettled:
    """回合真正结束：提交与交付都已完成，槽位现在才可放行下一张票。"""

    name: ClassVar[str] = "turn_settled"
    role_id: str
    turn_id: str
    phase: TurnPhase
    completed: bool = True


@dataclass(frozen=True)
class CancelTooLate:
    """取消到达时回合已过提交点，只能补偿，不能撤回。"""

    name: ClassVar[str] = "cancel_too_late"
    role_id: str
    turn_id: str
    reason: str = "postcommit"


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
    """单条输出交付失败，其余输出照常交付并发出补偿事实。"""

    name: ClassVar[str] = "output_dispatch_failed"
    output_id: str
    role_id: str
    turn_id: str
    error: str = ""
    executed: tuple[Action, ...] = ()
    failed_action: Action | None = None


@dataclass(frozen=True)
class OutputSkipped:
    """空输出（say=None 且无动作）跳过交付；区分沉默与被抑制。"""

    name: ClassVar[str] = "output_skipped"
    role_id: str
    turn_id: str = ""
    reason: str = "empty"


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
    """游戏下达取消命令（因）；后果见 TicketCanceled/TurnAborted/CancelTooLate。"""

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
    """Role 补丁已在提交点原子应用；patch 带实际 seq，trigger 保留来源。"""

    name: ClassVar[str] = "history_committed"
    role_id: str
    turn_id: str
    patch: "RolePatch"
    trigger: Effect
    knowledge_upto: int = 0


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
    request_work: bool = False
    detail: tuple[str, ...] = ()


@dataclass(frozen=True)
class EffectRejected:
    """效果被目标拒绝（未知 kind / 权限 / 校验失败）。"""

    name: ClassVar[str] = "effect_rejected"
    effect: Effect
    turn_id: str
    reason: str


@dataclass(frozen=True)
class ObservationRecorded:
    """一条感知观察已写入节点历史（不开回合也会记录）。"""

    name: ClassVar[str] = "observation_recorded"
    role_id: str
    event_kind: str
    source_id: str = ""
    seq: int = 0


@dataclass(frozen=True)
class TurnMetrics:
    """一个回合的观测指标：阶段耗时、上下文规模、provider 用量。"""

    name: ClassVar[str] = "turn_metrics"
    role_id: str
    turn_id: str
    timings_ms: dict[str, float] = field(default_factory=dict)
    prompt_chars: int = 0
    block_count: int = 0
    usage: dict = field(default_factory=dict)
    spoke: bool = True


@dataclass(frozen=True)
class CompensationNeeded:
    """交付失败或提交中关闭角色时发布的不可撤回补偿事实。"""

    name: ClassVar[str] = "compensation_needed"
    role_id: str
    turn_id: str
    kind: str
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
    | TicketQueued
    | TicketCanceled
    | ActivationDeferred
    | ActivationMerged
    | ActivationDropped
    | TurnSettled
    | CancelTooLate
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
