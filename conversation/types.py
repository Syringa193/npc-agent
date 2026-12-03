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
    TurnProduct,
    TurnToken,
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
    """输入激活三态：NEVER 只记录、AUTO 过闸门、FORCE 强制顶替开工。

    NEVER 不调模型；AUTO 先过全局硬闸门，再执行角色级策略；FORCE 跳过激活策略，
    忙时按顶替处理。该枚举只描述外部输入；策略结果由 ActivationDecision 的
    activate/replace 两个布尔表达，不返回本枚举。
    """

    NEVER = "never"
    AUTO = "auto"
    FORCE = "force"


@dataclass(frozen=True)
class ActivationDecision:
    """一次激活裁决：是否开工与忙时是否直接顶替。

    activate=False 只记录观察；activate=True 时正常出票。忙节点上 replace=False
    暂缓为可选 pending，replace=True 按顶替处理。replace 只能在 activate=True
    时出现；数值阈值属于策略内部实现，不进入本裁决。
    """

    activate: bool
    replace: bool = False
    reason: str = ""

    def __post_init__(self) -> None:
        """校验两个固定结论与原因类型。"""
        if not isinstance(self.activate, bool):
            raise TypeError("ActivationDecision.activate 必须是布尔值")
        if not isinstance(self.replace, bool):
            raise TypeError("ActivationDecision.replace 必须是布尔值")
        if self.replace and not self.activate:
            raise ValueError("ActivationDecision.replace 需要 activate=True")
        if not isinstance(self.reason, str):
            raise TypeError("ActivationDecision.reason 必须是字符串")


def merge_activation_decision(
    current: ActivationDecision, candidate: ActivationDecision
) -> ActivationDecision:
    """合并两条裁决：否决优先，其次顶替，最后保留已有结论。"""
    if not candidate.activate:
        return candidate
    if not current.activate:
        return current
    if candidate.replace:
        return candidate
    if current.replace:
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
    reason: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """校验三态与呈现方式，拒绝隐式的 None 或未知类别。"""
        if not isinstance(self.activation, Activation):
            raise TypeError("Effect.activation 必须是 Activation")
        if self.message_role not in ("user", "system"):
            raise ValueError("Effect.message_role 必须是 user/system")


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

    def record_observation(self, entry: HistoryEntry) -> None:
        """记录一条中立历史条目。"""
        ...

    def update_card(self, updates: dict) -> tuple[str, ...] | None:
        """通过角色域门面应用白名单卡更新。"""
        ...

    async def cancel(self, reason: str = "canceled") -> list[str]:
        """取消当前工作并返回被取消的排队票号。"""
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


def internal_cancel(target_id: str, reason: str = "canceled") -> Effect:
    """构造内部 cancel；空来源与 runtime_internal 避免与角色 id 碰撞。"""
    return Effect(
        source_id="",
        target_id=target_id,
        kind="cancel",
        reason=reason,
        meta={"runtime_internal": True},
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
    return permissions.get((source, target)) or permissions.get((source, "*"))


# -- 游戏视图 --------------------------------------------------------------


@dataclass(frozen=True)
class GameView:
    """游戏为某个角色构造的当前已知快照。"""

    role_id: str
    data: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """校验身份并隔离开放数据。"""
        if not isinstance(self.role_id, str) or not self.role_id:
            raise ValueError("GameView.role_id 必须是非空字符串")
        if not isinstance(self.data, dict):
            raise TypeError("GameView.data 必须是字典")
        object.__setattr__(self, "data", copy.deepcopy(self.data))


# -- 游戏输出 --------------------------------------------------------------


@dataclass
class GameResponse:
    """Runtime 交给游戏的最终输出，只包含台词与已解析动作。"""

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
        self, role_id: str, response: GameResponse, turn_id: str = ""
    ) -> list[Action]:
        """把中性响应交给游戏，返回真正执行的动作。"""
        ...


# -- 回合结果 --------------------------------------------------------------


@dataclass
class TurnResult:
    """一个对话回合的最终结果，也是 TurnCompleted 事件的载荷。"""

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


@dataclass(frozen=True)
class RuntimeResolution:
    """Runtime 已解析动作与效果、可提交交付的回合产物。"""

    product: TurnProduct
    response: GameResponse
    effects: tuple[Effect, ...]


@dataclass(frozen=True)
class TurnOutput:
    """一个已提交回合交给输出网关的完整信封。

    say_already_streamed 表示同一段台词已在提交前按增量交付；最终 dispatch 不再重复
    执行 Say，但仍把它计入已执行动作与传播事实。
    """

    token: TurnToken
    result: TurnResult
    say_already_streamed: bool = False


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
    """账本持有的唯一忙时暂缓意图，可按知识水位合并普通 defer。

    required=True 的 FORCE/顶替必须执行；普通 defer 若已被当前 Turn 看到则合并。
    future 保留调用方回执，enqueued_at 保留原始等待时间，插件不得私藏工作项。
    """

    trigger: Effect
    meta: dict[str, Any] = field(default_factory=dict)
    observation_seq: int = 0
    required: bool = False
    reason: str = ""
    enqueued_at: float = field(default_factory=time.monotonic)
    future: asyncio.Future | None = None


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
    """激活闸门策略看到的角色快照、触发效果与当前工作身份。"""

    role_id: str
    turn_id: str
    trigger: Effect
    role: "RoleView"
    current_ticket: AdmissionTicket | None = None


ActivationStrategy = Callable[
    [ActivationContext],
    ActivationDecision | Awaitable[ActivationDecision],
]
