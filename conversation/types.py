"""对话层合同：runtime / 插件 / 适配器共用的中性数据、事件总线与接缝载荷。

role 与 conversation 共用的基础类型（HistoryEntry、Message、LLM 合同、
ContextBlock、ToolCall、回合身份/相位、TurnProduct、role 自产事件）定义在
`conversation/role/types.py`，本合同反向引用；role 永不 import 本合同。

按阅读顺序分节：事件总线 → 激活输入与固定裁决 → Effect 合同 → 游戏视图 → 游戏输出 →
回合结果 → 调度请求与准入投影 → 提交前回合 → 表层插件接缝载荷。Effect 是外部
输入与节点操作的唯一合同：内容进入开放 data，核心只保留来源、收件人、呈现方式与
activation 等稳定投递字段，不解释内容分类或激活原因。效果机制在 effects.py，不放在
本合同；OutputSink、RuntimeResolution 与 TurnOutput 是 runtime 与输出适配器共用的
合同，输出网关实现仍留在 runtime/output.py。
"""

from __future__ import annotations

import asyncio
import copy
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, Protocol

from conversation.actions import Action
from conversation.role.hooks.hook_bus import HookBus
from conversation.role.types import (
    ContextBlock,
    HistoryEntry,
    HistoryObservation,
    TurnProduct,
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
    该枚举只描述"要不要"；忙时"和当前 Turn 的关系"由 ActivationStrength 表达，
    策略结果由 ActivationDecision 返回，不返回本枚举。
    """

    NEVER = "never"
    AUTO = "auto"
    FORCE = "force"


class ActivationStrength(str, Enum):
    """激活强度：新工作与当前 Turn/已有 pending 的关系。

    DEFER 暂缓合并，可被水位或 settle 策略合并掉；QUEUED 必跑，等当前 Turn
    settle 后出票；INTERRUPT 在提交点之前中止当前 Turn 再出票，提交点之后退化
    为 QUEUED。强度不等于"要不要"；FORCE 仍由 Activation 三态表达。
    """

    DEFER = "defer"
    QUEUED = "queued"
    INTERRUPT = "interrupt"

    @property
    def required(self) -> bool:
        """QUEUED/INTERRUPT 不允许被合并丢弃。"""
        return self is not ActivationStrength.DEFER


_STRENGTH_ORDER = {
    ActivationStrength.DEFER: 0,
    ActivationStrength.QUEUED: 1,
    ActivationStrength.INTERRUPT: 2,
}


def max_strength(
    left: ActivationStrength, right: ActivationStrength
) -> ActivationStrength:
    """返回两者中更强的激活强度。"""
    return left if _STRENGTH_ORDER[left] >= _STRENGTH_ORDER[right] else right


@dataclass(frozen=True)
class ActivationDecision:
    """一次激活裁决：是否开工与忙时采用什么强度。

    activate=False 只记录观察；activate=True 时正常出票。强度只决定新工作与
    当前 Turn/已有 pending 的关系；数值阈值属于策略内部实现，不进入本裁决。
    """

    activate: bool
    strength: ActivationStrength = ActivationStrength.DEFER
    reason: str = ""

    def __post_init__(self) -> None:
        """校验固定结论、强度类型与原因类型。"""
        if not isinstance(self.activate, bool):
            raise TypeError("ActivationDecision.activate 必须是布尔值")
        if not isinstance(self.strength, ActivationStrength):
            raise TypeError("ActivationDecision.strength 必须是 ActivationStrength")
        if not isinstance(self.reason, str):
            raise TypeError("ActivationDecision.reason 必须是字符串")


def merge_activation_decision(
    current: ActivationDecision, candidate: ActivationDecision
) -> ActivationDecision:
    """合并两条裁决：否决优先，其次取更强强度，同强度优先保留带原因的一方。"""
    if not candidate.activate:
        return candidate
    if not current.activate:
        return current
    if _STRENGTH_ORDER[candidate.strength] > _STRENGTH_ORDER[current.strength]:
        return candidate
    if _STRENGTH_ORDER[current.strength] > _STRENGTH_ORDER[candidate.strength]:
        return current
    if candidate.reason:
        return candidate
    return current


# -- 节点效果 --------------------------------------------------------------


@dataclass(frozen=True)
class Effect:
    """一条节点操作：外部输入与节点之间交流的唯一数据合同。

    source_id 为空表示管理者/外部来源，否则是角色节点。activation 始终显式属于
    每条 effect；默认 NEVER 保证普通信息只记录，希望开工的投递必须显式设置
    AUTO/FORCE。handler 只能请求或拒绝进入激活裁决，不能提升等级。message_role
    由投递方声明呈现方式，目标 Role 不再推断信息类别。
    """

    source_id: str
    target_id: str
    kind: str
    data: dict[str, Any] = field(default_factory=dict)
    message_role: str = "system"
    activation: Activation = Activation.NEVER
    strength: ActivationStrength = ActivationStrength.DEFER
    reason: str = ""
    meta: dict[str, Any] = field(default_factory=dict)
    idempotency_key: str = ""

    def __post_init__(self) -> None:
        """校验三态、强度、呈现方式与幂等键。"""
        if not isinstance(self.activation, Activation):
            raise TypeError("Effect.activation 必须是 Activation")
        if not isinstance(self.strength, ActivationStrength):
            raise TypeError("Effect.strength 必须是 ActivationStrength")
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

    id: str

    @property
    def role_view(self) -> "RoleView | None":
        """目标角色的只读视图；不存在时返回 None。"""
        ...

    def record_observation(
        self, observation: HistoryObservation | HistoryEntry
    ) -> None:
        """记录一条感知事件或已渲染历史条目。"""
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


def effect_turn_id(effect: Effect) -> str:
    """读取效果所属回合；回合内效果回退到 origin_turn_id。"""
    return str(effect.meta.get("turn_id", effect.meta.get("origin_turn_id", "")))


def internal_cancel(
    target_id: str, reason: str = "canceled", *, scope: str = "all"
) -> Effect:
    """构造内部 cancel；空来源与 runtime_internal 避免与角色 id 碰撞。"""
    return Effect(
        source_id="",
        target_id=target_id,
        kind="cancel",
        reason=reason,
        meta={"runtime_internal": True, "cancel_scope": scope},
    )


def parse_permission(data: dict | None) -> dict:
    """解析通道权限；缺省拒绝激活，非法可见性与写权限按关闭处理。"""
    data = data if isinstance(data, dict) else {}
    visible = data.get("visible", True)
    if not isinstance(visible, bool):
        visible = False
    can_activate = data.get("can_activate", False)
    if not isinstance(can_activate, bool):
        can_activate = False
    writes = data.get("writes", ())
    if isinstance(writes, str):
        writes = (writes,)
    elif not isinstance(writes, (list, tuple, set, frozenset)):
        writes = ()
    max_effects = _non_negative_int(data.get("max_effects", 2))
    return {
        "visible": visible,
        "can_activate": can_activate,
        "writes": frozenset(kind for kind in writes if isinstance(kind, str) and kind),
        "max_effects": max_effects,
    }


def _non_negative_int(value: Any) -> int:
    """解析非负整数配置；布尔、浮点小数与非法值一律按 0。"""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float):
        return max(0, int(value)) if value.is_integer() else 0
    if isinstance(value, str):
        try:
            return max(0, int(value))
        except ValueError:
            return 0
    return 0


def permission_for(
    permissions: dict[tuple[str, str], dict], source: str, target: str
) -> dict | None:
    """按精确边优先、源通配边回退查找通道权限。"""
    exact = permissions.get((source, target))
    if exact is not None:
        return exact
    return permissions.get((source, "*"))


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
    """对话层唯一的外部输出通道，一次 dispatch 逻辑交付一个 Turn。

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


# -- 回合结果 --------------------------------------------------------------


@dataclass
class TurnResult:
    """一个对话回合的结果，也承载每个 step 的独立结果。

    聚合结果的 `steps` 保存逐步结果；`response` 取最后一个 step，
    `executed`/`effects`/`spoke` 是全部 step 的合计。
    """

    role_id: str
    turn_id: str
    turn_seq: int
    response: GameResponse
    executed: list[Action]
    blocks: list[ContextBlock]
    spoke: bool = True
    metrics: dict = field(default_factory=dict)
    effects: list[Effect] = field(default_factory=list)
    knowledge_upto: int = 0
    step_index: int = 0
    steps: tuple["TurnResult", ...] = ()


@dataclass(frozen=True)
class RuntimeResolution:
    """Runtime 已解析动作与效果、可提交交付的回合产物。"""

    product: TurnProduct
    response: GameResponse
    effects: tuple[Effect, ...]


@dataclass(frozen=True)
class TurnOutput:
    """一个已提交回合交给输出网关的完整信封。

    streamed_say 是提交前已经流出的台词前缀；最终 dispatch 只交付未流出的后缀。
    前缀不可撤回：若完整 say 与前缀不一致，仍以完整 say 为准，前缀只用于去重。
    """

    token: TurnToken
    result: TurnResult
    say_already_streamed: bool = False
    streamed_say: str = ""


# -- 调度请求与准入投影 ----------------------------------------------------


@dataclass(frozen=True)
class AdmissionTicket:
    """准入账本发出的取餐票，叫号后才成为带失效令牌的 Turn。

    ticket_id 与 token.turn_id 共用字符串；trigger/meta 是开放工作载荷，
    observation_seq 是本票触发观察的历史记录序号，供上下文排除重复输入；
    enqueued_at 使用单调时钟供 aging 按真实等待时间排序。票本身不是 Turn，
    也没有 phase。
    """

    role_id: str
    token: TurnToken
    trigger: Effect
    observation_seq: int = 0
    meta: dict[str, Any] = field(default_factory=dict)
    enqueued_at: float = field(default_factory=time.monotonic)

    @property
    def ticket_id(self) -> str:
        """取餐票身份；叫号后与回合身份共享同一字符串。"""
        return self.token.turn_id


@dataclass
class PendingActivation:
    """账本持有的唯一忙时意图批次：多个触发合并，settle 时统一裁决。

    trigger 是最近一次触发（用于尾部渲染）；triggers 保留合并进来的全部触发。
    futures 是所有调用方的回执，出票时共享同一回合结果，丢弃时统一落 None。
    required=True 的强度不允许被水位合并；observation_seq 取最大水位，
    enqueued_at 取最早时间供 aging 使用。
    """

    trigger: Effect
    meta: dict[str, Any] = field(default_factory=dict)
    observation_seq: int = 0
    required: bool = False
    reason: str = ""
    enqueued_at: float = field(default_factory=time.monotonic)
    triggers: tuple[Effect, ...] = ()
    futures: list[asyncio.Future] = field(default_factory=list)
    strength: ActivationStrength = ActivationStrength.DEFER

    def all_futures(self) -> list[asyncio.Future]:
        """返回全部需要落定的调用方回执副本。"""
        return list(self.futures)


class SlotState(Enum):
    """角色账本的只读投影：空闲 / 暂缓 / 排队 / 运行。"""

    IDLE = "idle"
    PENDING = "pending"
    QUEUED = "queued"
    RUNNING = "running"


# -- 提交前回合 ------------------------------------------------------------


@dataclass(frozen=True)
class PreparedTurn:
    """模型已路由、尚未提交的回合；S11 可改写整个产品或拒绝。"""

    role_id: str
    token: TurnToken
    ticket: AdmissionTicket
    product: TurnProduct
    blocks: tuple[ContextBlock, ...]
    metrics: dict[str, Any]


# -- 表层插件接缝载荷 ------------------------------------------------------


@dataclass(frozen=True)
class ActivationContext:
    """激活闸门策略看到的角色快照、触发效果与当前工作身份。

    recheck=True 表示这是 settle 时对已进入 pending 的意图做二次判断，
    策略可据此跳过只在"新输入到达时"成立的时间/冷却规则。
    """

    role_id: str
    turn_id: str
    trigger: Effect
    role: "RoleView"
    current_ticket: AdmissionTicket | None = None
    recheck: bool = False


ActivationStrategy = Callable[
    [ActivationContext],
    ActivationDecision | Awaitable[ActivationDecision],
]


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
    """启动对账发现的一条不完整 Turn（或已发票未叫号意图）。"""

    role_id: str
    turn_id: str
    status: str
    phase: str = ""
    trigger: Effect | None = None
    observation_seq: int = 0
    knowledge_upto: int = 0
    strength: ActivationStrength = ActivationStrength.DEFER
    committed: bool = False
    steps_committed: int = 0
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
    旧记录没有载荷时为 None，宿主只能按身份登记处理结论。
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
