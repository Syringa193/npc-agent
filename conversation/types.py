"""对话层合同：runtime / 插件 / 适配器共用的中性数据、事件总线与接缝载荷。

role 与 conversation 共用的基础类型（HistoryEntry、Message、LLM 合同、
ContextBlock、ToolCall、回合身份/相位、StepProduct、role 自产事件）定义在
`conversation/role/types.py`，本合同反向引用；role 永不 import 本合同。

按阅读顺序分节：事件总线 → 激活输入与固定裁决 → Effect 合同 → 游戏视图 → 游戏输出 →
回合与 step 结果 → 调度请求与准入投影 → 提交前 step → 生命周期终止与启动对账 → 表层插件接缝载荷。Effect 是外部
输入与节点操作的唯一合同：内容进入开放 data，核心只保留来源、收件人、呈现方式与
activation 等稳定投递字段，不解释内容分类或激活原因。效果机制在 effects.py，不放在
本合同；OutputSink 是 runtime 与输出适配器共用的合同，StepOutput 在
runtime/output.py，ResolvedStep 在 runtime/turn.py。
"""

from __future__ import annotations

import copy
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, Protocol

from conversation.actions import Action, Say
from conversation.role.hooks.hook_bus import HookBus
from conversation.role.types import (
    ContextBlock,
    HistoryObservation,
    StepProduct,
    TurnToken,
    set_frozen_fields,
)

if TYPE_CHECKING:
    from conversation.role.types import RoleView

# -- 事件总线 --------------------------------------------------------------


class EventStream:
    """只读事件流：按事件类型或稳定名称订阅与广播。"""

    def __init__(self) -> None:
        """创建事件总线。"""
        self._bus = HookBus()

    def on_event(self, event_cls: type, fn: Callable) -> Callable[[], None]:
        """订阅某个事件类型，返回退订函数。"""
        return self._bus.on_observe(event_cls.name, fn)

    def on_observe(self, name: str, fn: Callable) -> Callable[[], None]:
        """按稳定名称订阅事件，返回退订函数。"""
        return self._bus.on_observe(name, fn)

    async def emit(self, event: object) -> None:
        """广播一条已发生的事实。"""
        await self._bus.observe(event.name, event)


class EventStreamView:
    """事件流的只读订阅投影，不暴露广播入口。"""

    __slots__ = ("_events",)

    def __init__(self, events: EventStream) -> None:
        """绑定真实事件流。"""
        self._events = events

    def on_event(self, event_cls: type, fn: Callable) -> Callable[[], None]:
        """订阅某个事件类型，返回退订函数。"""
        return self._events.on_event(event_cls, fn)

    def on_observe(self, name: str, fn: Callable) -> Callable[[], None]:
        """按稳定名称订阅事件，返回退订函数。"""
        return self._events.on_observe(name, fn)


# -- 激活三态与裁决 --------------------------------------------------------


class Activation(str, Enum):
    """输入激活三态：NEVER 只记录、AUTO 过闸门、FORCE 强制开工。

    NEVER 不调模型；AUTO 先过全局硬闸门，再执行角色级策略；FORCE 跳过激活策略。
    该枚举只回答"有没有工作"，不再表达忙时关系；只有 FORCE 可以另带
    `Effect.preempt`，决定是否在提交点前中止当前 Turn。
    """

    NEVER = "never"
    AUTO = "auto"
    FORCE = "force"


@dataclass(frozen=True)
class ActivationDecision:
    """一次激活裁决：是否开工与可观测原因。

    activate=False 只记录观察；activate=True 时按 AUTO 语义出票或进入软待定。
    数值阈值属于策略内部实现，不进入本裁决；策略不能代替发送方承诺"必做"。
    """

    activate: bool
    reason: str = ""

    def __post_init__(self) -> None:
        """校验结论与原因类型。"""
        if not isinstance(self.activate, bool):
            raise TypeError("ActivationDecision.activate 必须是布尔值")
        if not isinstance(self.reason, str):
            raise TypeError("ActivationDecision.reason 必须是字符串")


# -- 节点效果 --------------------------------------------------------------


@dataclass(frozen=True)
class Effect:
    """一条节点操作：外部输入与节点之间交流的唯一数据合同。

    source_id 为空表示管理者/外部来源，否则是角色节点。activation 始终显式属于
    每条 effect；默认 NEVER 保证普通信息只记录，希望开工的投递必须显式设置
    AUTO/FORCE。preempt 只属于 FORCE，表示当前 Turn 在提交点前时是否中止它；
    handler 只能请求或拒绝进入激活裁决，不能提升等级。message_role 由投递方
    声明呈现方式，目标 Role 不再推断信息类别。
    """

    source_id: str
    target_id: str
    kind: str
    activation: Activation = Activation.NEVER
    preempt: bool = False
    message_role: str = "system"
    reason: str = ""
    idempotency_key: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """校验三态、抢占修饰、呈现方式与幂等键。"""
        if not isinstance(self.activation, Activation):
            raise TypeError("Effect.activation 必须是 Activation")
        if not isinstance(self.preempt, bool):
            raise TypeError("Effect.preempt 必须是布尔值")
        if self.preempt and self.activation is not Activation.FORCE:
            raise ValueError("Effect.preempt 仅允许与 FORCE 搭配")
        if self.message_role not in ("user", "system"):
            raise ValueError("Effect.message_role 必须是 user/system")
        if not isinstance(self.idempotency_key, str):
            raise TypeError("Effect.idempotency_key 必须是字符串")


class EffectCodec(Protocol):
    """可声明效果的注册项：负责模型数据解析与 schema。"""

    def parse(self, item: dict[str, Any]) -> "Effect":
        """解析并校验效果字段。"""
        ...

    def schema(self) -> dict[str, Any]:
        """返回效果字段的 JSON schema。"""
        ...


class EffectTarget(Protocol):
    """效果 handler 可见的窄节点接口，不暴露 runtime 私有执行骨架。"""

    @property
    def role_view(self) -> "RoleView | None":
        """目标角色的只读视图；不存在时返回 None。"""
        ...

    def record_observation(self, observation: HistoryObservation) -> None:
        """记录一条感知事件；渲染与信任由角色历史统一决定。"""
        ...

    def update_card(self, updates: dict) -> tuple[str, ...] | None:
        """通过角色域门面应用白名单卡更新。"""
        ...

    async def cancel(
        self, reason: str = "canceled", *, scope: str = "all"
    ) -> list[str]:
        """取消当前工作并返回被取消的排队票号；scope=all 时同时清 pending。"""
        ...


@dataclass(frozen=True)
class EffectResult:
    """效果 handler 的受理结果，包含是否请求进入激活裁决、原因与开放细节。"""

    request_work: bool
    reason: str = ""
    detail: tuple[str, ...] = ()


EffectHandler = Callable[
    [EffectTarget, Effect], EffectResult | Awaitable[EffectResult]
]


@dataclass(frozen=True)
class EffectDrop:
    """输入或路由中间件的丢弃决定：保留当前效果与可观测原因。"""

    effect: Effect
    reason: str


@dataclass(frozen=True)
class InboundDrop:
    """入站中间件的通用丢弃结果，不是节点操作本身。"""

    event: object
    reason: str


@dataclass(frozen=True)
class EffectReceipt:
    """一次效果投递的回执：是否受理、原因与可能产生的回合结果。"""

    accepted: bool
    reason: str = ""
    turn_result: "TurnResult | None" = None


# -- 游戏视图 --------------------------------------------------------------


@dataclass(frozen=True)
class GameView:
    """游戏为某个角色构造的当前已知快照。"""

    role_id: str
    data: dict[str, Any] = field(default_factory=dict)
    revision: int = 0

    def __post_init__(self) -> None:
        """校验身份与版本并隔离开放数据。"""
        if not isinstance(self.role_id, str) or not self.role_id:
            raise ValueError("GameView.role_id 必须是非空字符串")
        if not isinstance(self.data, dict):
            raise TypeError("GameView.data 必须是字典")
        if isinstance(self.revision, bool) or not isinstance(self.revision, int):
            raise TypeError("GameView.revision 必须是整数")
        if self.revision < 0:
            raise ValueError("GameView.revision 必须是非负整数")
        set_frozen_fields(self, data=copy.deepcopy(self.data))


# -- 游戏输出 --------------------------------------------------------------


@dataclass
class GameResponse:
    """Runtime 交给游戏的中性输出（步或聚合），只包含台词与已解析动作。"""

    say: str | None
    actions: list[Action]


class ActionDispatchError(RuntimeError):
    """动作分发中途失败，保留已确认执行前缀与失败动作。

    OutputSink 无法回滚已经执行的动作，因此用该合同把部分事实交回 OutputGateway；
    未知异常仍无法证明任何动作已执行，只能按空结果补偿。
    """

    def __init__(
        self,
        message: str,
        *,
        executed: tuple[Action, ...] = (),
        failed_action: Action | None = None,
    ) -> None:
        """保存失败原因、已执行前缀与当前失败动作。"""
        super().__init__(message)
        self.executed = tuple(executed)
        self.failed_action = failed_action


class OutputSink(Protocol):
    """对话层唯一的外部输出通道，一次 dispatch 逻辑交付一个 step。

    实现可逐项 await，因此不承诺跨回合物理连续；中途失败应抛 ActionDispatchError，
    携带已经确认的执行前缀，便于网关保留事实并补偿。可选实现 `stream_say` 与
    `end_stream` 以支持提交前台词增量。
    """

    async def dispatch(
        self,
        role_id: str,
        response: GameResponse,
        turn_id: str = "",
        step: int = 0,
        trace_id: str = "",
    ) -> list[Action]:
        """把中性响应交给游戏，返回真正执行的动作。"""
        ...


# -- 回合与 step 结果 ------------------------------------------------------


@dataclass
class StepResult:
    """一个 step 的提交与交付结果；step 是提交和交付的最小单位。"""

    step_index: int
    response: GameResponse
    executed: list[Action]
    blocks: list[ContextBlock]
    effects: list[Effect] = field(default_factory=list)
    metrics: dict = field(default_factory=dict)

    @property
    def spoke(self) -> bool:
        """本步是否实际执行了台词。"""
        return any(isinstance(action, Say) for action in self.executed)


@dataclass
class TurnResult:
    """一个对话回合的汇总结果；逐步产物保存在 steps。

    顶层视图由 steps 派生：`response`/`blocks`/`step_index` 取最后一步，
    `executed`/`effects`/`spoke` 是全部 step 的合计。
    """

    role_id: str
    turn_id: str
    turn_seq: int
    steps: tuple[StepResult, ...]
    knowledge_upto: int = 0
    metrics: dict = field(default_factory=dict)

    @property
    def response(self) -> GameResponse:
        """最后一步的对外响应；没有 step 时返回空响应。"""
        return self.steps[-1].response if self.steps else GameResponse(None, [])

    @property
    def executed(self) -> list[Action]:
        """全部 step 实际执行的动作。"""
        return [action for step in self.steps for action in step.executed]

    @property
    def effects(self) -> list[Effect]:
        """全部 step 实际发送的效果。"""
        return [effect for step in self.steps for effect in step.effects]

    @property
    def spoke(self) -> bool:
        """本回合是否有任一步实际执行了台词。"""
        return any(step.spoke for step in self.steps)

    @property
    def blocks(self) -> list[ContextBlock]:
        """最后一步的上下文块；没有 step 时为空。"""
        return list(self.steps[-1].blocks) if self.steps else []

    @property
    def step_index(self) -> int:
        """最后一步的序号；没有 step 时为 0。"""
        return self.steps[-1].step_index if self.steps else 0


# -- 调度请求与准入投影 ----------------------------------------------------


@dataclass(frozen=True)
class AdmissionTicket:
    """准入账本发出的取餐票，叫号后才成为带失效令牌的 Turn。

    ticket_id 与 token.turn_id 共用字符串；trigger/meta 是开放工作载荷，
    observation_seq 是本票触发观察的历史记录序号，供上下文排除重复输入；
    required 标记该票来自必跑工作；enqueued_at 使用单调时钟供 aging 按真实
    等待时间排序。票本身不是 Turn，也没有 phase；角色身份由 token 派生。
    """

    token: TurnToken
    trigger: Effect
    observation_seq: int = 0
    meta: dict[str, Any] = field(default_factory=dict)
    enqueued_at: float = field(default_factory=time.monotonic)
    required: bool = False

    @property
    def role_id(self) -> str:
        """持票角色身份；与 token.role_id 同源。"""
        return self.token.role_id

    @property
    def ticket_id(self) -> str:
        """取餐票身份；叫号后与回合身份共享同一字符串。"""
        return self.token.turn_id


class SlotState(Enum):
    """角色账本的只读投影：空闲 / 暂缓 / 排队 / 运行。"""

    IDLE = "idle"
    PENDING = "pending"
    QUEUED = "queued"
    RUNNING = "running"


@dataclass(frozen=True)
class InspectionSnapshot:
    """稳定的外部只读观察投影，所有字段都可 JSON 化。

    只汇总现有 snapshot 数据，不暴露活对象、不改变运行时行为；宿主面板与
    Studio 调试面消费同一份结构，避免各自猜测内部 snapshot 形状。
    """

    roles: list[dict[str, Any]]
    topology: dict[str, Any]
    scheduler: dict[str, Any]
    usage: dict[str, Any]
    recovery: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        """返回独立副本，调用方修改不会污染其他观察者。"""
        return copy.deepcopy(
            {
                "roles": self.roles,
                "topology": self.topology,
                "scheduler": self.scheduler,
                "usage": self.usage,
                "recovery": self.recovery,
            }
        )


# -- 提交前 step ------------------------------------------------------------


@dataclass(frozen=True)
class PreparedStep:
    """模型已路由、尚未提交的 step；S11 可改写整个产品或拒绝。

    role_id 与 token 同源，只作为只读身份投影。
    """

    token: TurnToken
    ticket: AdmissionTicket
    product: StepProduct
    blocks: tuple[ContextBlock, ...]
    metrics: dict[str, Any]

    @property
    def role_id(self) -> str:
        """本 step 的角色身份；与 token.role_id 同源。"""
        return self.token.role_id


# -- 生命周期终止与启动对账 --------------------------------------------------


class TurnAbortOutcome(str, Enum):
    """主动关闭一个 Turn 的结果。"""

    ABORTED = "aborted"
    COMPENSATED = "compensated"
    NO_TURN = "no_turn"
    TIMEOUT = "timeout"


class RecoveryAction(str, Enum):
    """启动对账时上层对不完整 Turn 的处理选择。"""

    REPAIR = "repair"
    REPAIR_AND_RESTART = "repair_and_restart"


@dataclass(frozen=True)
class IncompleteTurn:
    """启动对账发现的一条不完整 Turn（或已发票未叫号意图）。

    required=True 表示该工作来自 FORCE，重启后必须继续；记录缺失该字段时按 False。
    restart_attempts 是这张票之前已经消费过的重开次数；restart_exhausted 由
    启动对账在达到上限后标记，表示只修复、不再自动重开。
    """

    role_id: str
    turn_id: str
    status: str
    trigger: Effect | None = None
    observation_seq: int = 0
    required: bool = False
    committed: bool = False
    steps_committed: int = 0
    restart_attempts: int = 0
    restart_exhausted: bool = False
    ticket_meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class IncompleteAction:
    """启动对账发现的未落地动作：有 intent 无 result。"""

    role_id: str
    turn_id: str
    action_id: str
    action_type: str = ""
    action: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class IncompleteEffect:
    """启动对账发现的未落地效果：有 intent 无 receipt。

    effect 是从 intent 载荷重建的完整效果，供宿主判断重放或补偿；
    载荷无法解码时为 None，宿主只能按身份登记处理结论。
    """

    idempotency_key: str
    target_id: str
    source_id: str = ""
    kind: str = ""
    turn_id: str = ""
    effect: Effect | None = None


@dataclass(frozen=True)
class RecoveryReport:
    """一次启动对账的完整报告。"""

    turns: tuple[IncompleteTurn, ...] = ()
    actions: tuple[IncompleteAction, ...] = ()
    effects: tuple[IncompleteEffect, ...] = ()


RecoveryPolicy = Callable[[IncompleteTurn], RecoveryAction]


# -- 表层插件接缝载荷 ------------------------------------------------------


@dataclass(frozen=True)
class ActivationContext:
    """激活闸门策略看到的角色快照、触发效果与当前工作身份。

    role_id 与 turn_id 是从角色快照和当前票派生的只读身份，避免策略看到
    与快照不一致的第二份身份。recheck=True 表示这是 settle 时对已进入
    pending 的意图做二次判断，策略可据此跳过只在"新输入到达时"成立的
    时间/冷却规则。
    """

    trigger: Effect
    role: "RoleView"
    current_ticket: AdmissionTicket | None = None
    recheck: bool = False

    @property
    def role_id(self) -> str:
        """目标角色身份；由 role 快照提供。"""
        return self.role.card.id

    @property
    def turn_id(self) -> str:
        """当前票的回合身份；没有活跃票时为空字符串。"""
        return (
            self.current_ticket.token.turn_id
            if self.current_ticket is not None
            else ""
        )


ActivationStrategy = Callable[
    [ActivationContext],
    ActivationDecision | Awaitable[ActivationDecision],
]
