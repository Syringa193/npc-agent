"""对话层合同：runtime / 插件 / 适配器共用的中性数据与插件接缝载荷。

role 与 conversation 共用的基础类型（HistoryEntry、Message、LLM 合同、
ContextBlock、ToolCall、回合身份/相位、TurnProduct、role 自产事件）定义在
`conversation/role/types.py`，本合同反向引用；role 永不 import 本合同。

按阅读顺序分节：激活三态 → Effect 合同 → 感知输入 → 游戏输出 →
回合结果 → 调度请求与准入投影 → 提交前回合 → 表层插件接缝载荷。感知内容统一进入
开放 payload；核心只保留收件人、来源、呈现方式与 activation 等稳定投递字段，
不解释内容分类或激活原因。EventStream 与效果机制分别在 event_stream.py 和
effects.py，不放在本合同。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, Protocol

from conversation.actions import Action
from conversation.role.types import (
    ContextBlock,
    HistoryEntry,
    TurnPhase,
    TurnToken,
    TurnProduct,
)

if TYPE_CHECKING:
    from conversation.role.types import RoleView

# -- 激活三态 --------------------------------------------------------------


class Activation(str, Enum):
    """激活三态：NEVER 只记录、AUTO 过闸门、FORCE 强制顶替开工。

    NEVER 不调模型；AUTO 由唯一激活策略链裁决；FORCE 跳过闸门与忙时策略并生成
    required pending。策略只能返回本枚举，不兼容 bool 或其他隐式默认。
    """

    NEVER = "never"
    AUTO = "auto"
    FORCE = "force"


# -- 节点效果 --------------------------------------------------------------


@dataclass(frozen=True)
class Effect:
    """一条节点效果：稳定控制字段加上由 handler 解释的开放数据。

    activation 始终显式属于每条 effect；默认 NEVER 保证普通信息只记录，希望开工的
    投递必须显式设置 AUTO/FORCE。handler 只能请求或拒绝进入激活裁决，不能提升等级。
    message_role 由投递方声明呈现方式，目标 Role 不再推断信息类别。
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
    def role_view(self) -> Any | None:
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
    """路由中间件的丢弃决定：保留当前效果与可观测原因。"""

    effect: Effect
    reason: str


@dataclass(frozen=True)
class EffectReceipt:
    """一次效果投递的回执：是否受理、原因与可能产生的回合结果。"""

    effect: Effect
    accepted: bool
    reason: str = ""
    turn_result: "TurnResult | None" = None


# -- 感知输入 --------------------------------------------------------------


@dataclass(frozen=True)
class PerceivedEvent:
    """外部投递给一个角色的信号：稳定控制字段加上开放内容。"""

    role_id: str
    payload: dict[str, Any] = field(default_factory=dict)
    source_id: str | None = None
    message_role: str = "system"
    activation: Activation = Activation.NEVER
    meta: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """校验三态与呈现方式，保持外部输入合同统一。"""
        if not isinstance(self.activation, Activation):
            raise TypeError("PerceivedEvent.activation 必须是 Activation")
        if self.message_role not in ("user", "system"):
            raise ValueError("PerceivedEvent.message_role 必须是 user/system")


@dataclass(frozen=True)
class StateUpdate:
    """世界状态变化 -> 只更新游戏状态，不调 LLM，不开回合。"""

    updates: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class InboundDrop:
    """输入中间件的丢弃决定：保留当前信号与可观测原因。"""

    event: object
    reason: str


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


# -- 调度请求与准入投影 ----------------------------------------------------


@dataclass(frozen=True)
class AdmissionTicket:
    """准入账本发出的取餐票，叫号后才成为带失效令牌的 Turn。

    ticket_id 与 token.turn_id 共用字符串；trigger/meta 是开放工作载荷，enqueued_at
    使用单调时钟供 aging 按真实等待时间排序。票本身不是 Turn，也没有 phase。
    """

    role_id: str
    token: TurnToken
    trigger: Effect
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


@dataclass(frozen=True)
class BusyContext:
    """忙时策略的只读输入，返回 replace 或 defer 建议。"""

    role_id: str
    turn_id: str
    stage: str
    trigger: Effect
    role: "RoleView"
    ticket: AdmissionTicket | None = None
    turn_phase: TurnPhase | None = None
    can_cancel: bool = False
    pending: PendingActivation | None = None
