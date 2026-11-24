"""对话层类型枢纽：跨子域与跨层的中性合同。

按阅读顺序分节：回合意图/身份 → Effect 与效果机制 → 感知输入 → 工具调用 →
LLM 消息 → 上下文块 → 角色响应 → 回合相位与结果 → 调度请求 → 插件接缝载荷。

适配器可 import 本合同来构造/读取数据；节点写入仍只走 effect，读取仍走
facade 查询。插件接缝载荷（EffectResult/ActivationContext 等）必须留在这里：
插件不能 import runtime，只能从合同模块拿类型。单域专用类型在 role/types.py。

感知内容统一进入开放 payload；核心只保留收件人、来源、显式 intent 与
can_activate 等稳定投递字段，不解释内容分类。
"""

from __future__ import annotations

import hashlib
import inspect
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import Enum, IntEnum
from typing import TYPE_CHECKING, Any, Protocol

from conversation.actions import Action

if TYPE_CHECKING:
    from conversation.role.types import RoleView

# -- 回合意图 --------------------------------------------------------------

REPLY = "reply"
REACT = "react"
INITIATE = "initiate"


# -- 回合身份与中止 --------------------------------------------------------


class TurnAbortedError(Exception):
    """协作中止：角色运行时置位或令牌过期后，循环在阶段边界抛出。

    硬打断（立刻中断进行中的 LLM 请求）用 asyncio 任务取消，
    调度器捕获 CancelledError 后同样走 ABORTED 终态。
    """

    def __init__(
        self,
        message: str = "",
        reason: str = "aborted",
        phase: TurnPhase | None = None,
    ) -> None:
        """保存中止原因与发生阶段。"""
        super().__init__(message)
        self.reason = reason
        self.phase = phase


@dataclass(frozen=True)
class TurnToken:
    """一个回合的身份。

    turn_seq 是全局生成序号（只做观测与稳定排序）；generation 是节点维护
    的版本号，回合失效看它：变化表示该回合已被更新触发取代，提交前校验。
    """

    turn_id: str
    role_id: str
    turn_seq: int
    generation: int


# -- 节点效果 --------------------------------------------------------------


@dataclass(frozen=True)
class Effect:
    """一条节点效果：稳定控制字段加上由 handler 解释的开放数据。"""

    source_id: str
    target_id: str
    kind: str
    data: dict[str, Any] = field(default_factory=dict)
    intent: str = REACT
    activate: bool | None = None
    reason: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


class EffectCodec(Protocol):
    """可声明效果的注册项：负责模型数据解析与 schema。"""

    def parse(self, item: dict[str, Any]) -> "Effect":
        """解析并校验效果字段。"""
        ...

    def schema(self) -> dict[str, Any]:
        """返回效果字段的 JSON schema。"""
        ...


@dataclass(frozen=True)
class GenericEffectCodec:
    """通用效果 codec：保留 target/reason/data 的开放信封。"""

    def parse(self, item: dict[str, Any]) -> "Effect":
        """解析通用效果信封，专属字段进入 data。"""
        if not isinstance(item, dict):
            raise ValueError("效果必须是对象")
        target = item.get("target", item.get("target_id"))
        reason = item.get("reason", "")
        if not isinstance(target, str) or not target:
            raise ValueError("效果 target 必须是非空字符串")
        if not isinstance(reason, str):
            raise ValueError("效果 reason 必须是字符串")
        activate = item.get("activate")
        if activate is not None and not isinstance(activate, bool):
            raise ValueError("效果 activate 必须是 true/false")
        known = {
            "kind",
            "target",
            "target_id",
            "activate",
            "reason",
            "data",
        }
        extra = {key: value for key, value in item.items() if key not in known}
        explicit = item.get("data")
        if isinstance(explicit, dict):
            extra = {**explicit, **extra}
        return Effect(
            source_id="",
            target_id=target,
            kind=str(item.get("kind", "")),
            reason=reason,
            data=extra,
            activate=activate,
        )

    def schema(self) -> dict[str, Any]:
        """返回通用效果信封 schema。"""
        return {
            "type": "object",
            "properties": {
                "kind": {"type": "string"},
                "target": {"type": "string"},
                "activate": {"type": "boolean"},
                "reason": {"type": "string"},
                "data": {"type": "object"},
            },
            "required": ["kind", "target"],
        }


@dataclass(frozen=True)
class EffectResult:
    """效果 handler 的返回值：是否请求开工 + 原因 + 可选细节。

    detail 由具体 kind 解释（cancel 返回被取消的 turn_id、卡更新返回生效
    字段），仅用于观测事件；核心不解释其语义。
    """

    activate: bool
    reason: str = ""
    detail: tuple[str, ...] = ()


class EffectTarget(Protocol):
    """效果 handler 可见的窄节点接口，不暴露 runtime 私有执行骨架。"""

    id: str

    @property
    def role(self) -> Any | None:
        """活角色门面；只允许调用角色域公共写方法。"""
        ...

    def record_observation(self, entry: "HistoryEntry") -> None:
        """记录一条中立历史条目。"""
        ...

    def cancel(self, reason: str = "canceled") -> list[str]:
        """取消当前工作并返回被取消的排队回合。"""
        ...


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
    turn_result: TurnResult | None = None


class EffectRegistry:
    """效果注册表：kind -> handler；未知 kind 返回 None。

    handler 在目标节点内执行，第一参数是窄 EffectTarget；支持同步或异步
    返回。新增效果类型由插件注册，不修改核心 if/elif。

    declarable 标记该 kind 是否允许由 LLM 输出声明；默认 False。核心 kind
    与内部插件 kind 都不可被模型直接声明，避免模型越权改节点/角色。
    """

    def __init__(self) -> None:
        """创建处理器表、描述表与可声明集合。"""
        self._handlers: dict[str, EffectHandler] = {}
        self._descriptions: dict[str, str] = {}
        self._declarable: set[str] = set()
        self._codecs: dict[str, EffectCodec] = {}

    def register(
        self,
        kind: str,
        handler: EffectHandler,
        description: str = "",
        *,
        declarable: bool = False,
        codec: EffectCodec | None = None,
    ) -> Callable[[], None]:
        """注册效果处理器与可选 codec，返回撤销函数。"""
        prev_handler = self._handlers.get(kind)
        prev_desc = self._descriptions.get(kind)
        prev_declarable = kind in self._declarable
        prev_codec = self._codecs.get(kind)
        self._handlers[kind] = handler
        self._descriptions[kind] = description or kind
        if codec is None:
            self._codecs.pop(kind, None)
        else:
            self._codecs[kind] = codec
        if declarable:
            self._declarable.add(kind)
        else:
            self._declarable.discard(kind)

        def remove() -> None:
            """撤销本次注册并恢复旧处理器、codec 与可声明标记。"""
            if self._handlers.get(kind) is handler:
                if prev_handler is None:
                    self._handlers.pop(kind, None)
                    self._descriptions.pop(kind, None)
                else:
                    self._handlers[kind] = prev_handler
                    self._descriptions[kind] = prev_desc
                if prev_codec is None:
                    self._codecs.pop(kind, None)
                else:
                    self._codecs[kind] = prev_codec
                if prev_declarable:
                    self._declarable.add(kind)
                else:
                    self._declarable.discard(kind)

        return remove

    def kinds(self) -> tuple[str, ...]:
        """返回排序后的全部已知效果 kind（观测用）。"""
        return tuple(sorted(self._descriptions))

    def declarable_kinds(self) -> tuple[str, ...]:
        """返回允许 LLM 声明的效果 kind（提示词与解析器共用）。"""
        return tuple(sorted(self._declarable))

    def parse_declarable(self, kind: str, item: dict[str, Any]) -> Effect:
        """用该 kind 的 codec 解析模型效果；未注册 codec 时用通用信封。"""
        if kind not in self._declarable:
            raise ValueError(f"未知内部效果: {kind}")
        codec = self._codecs.get(kind) or GenericEffectCodec()
        effect = codec.parse(item)
        if effect.kind != kind:
            raise ValueError("效果 codec 返回了不一致的 kind")
        return effect

    def schemas(self) -> dict[str, dict[str, Any]]:
        """返回全部可声明效果的 JSON schema。"""
        return {
            kind: (self._codecs.get(kind) or GenericEffectCodec()).schema()
            for kind in sorted(self._declarable)
        }

    async def apply(
        self, node: EffectTarget, effect: Effect
    ) -> EffectResult | None:
        """应用效果；未知 kind 返回 None，异步 handler 在此等待。"""
        handler = self._handlers.get(effect.kind)
        if handler is None:
            return None
        result = handler(node, effect)
        if inspect.isawaitable(result):
            result = await result
        return result


def default_effect_registry() -> EffectRegistry:
    """核心空注册表；内置 kind 由 runtime 装配时注册，语义 kind 由插件注册。"""
    return EffectRegistry()


# -- 感知输入 --------------------------------------------------------------


@dataclass(frozen=True)
class PerceivedEvent:
    """外部投递给一个角色的信号：稳定控制字段加上开放内容。"""

    role_id: str
    payload: dict[str, Any] = field(default_factory=dict)
    source_id: str | None = None
    intent: str = REACT
    can_activate: bool = True
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class HistoryEntry:
    """角色历史中的中立记录；内容形状由游戏与插件定义。"""

    kind: str
    payload: dict[str, Any] = field(default_factory=dict)
    source_id: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class StateUpdate:
    """世界状态变化 -> 只更新游戏状态，不调 LLM，不开回合。"""

    updates: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class InboundDrop:
    """输入中间件的丢弃决定：保留当前信号与可观测原因。"""

    event: object
    reason: str


# -- 工具调用 --------------------------------------------------------------


@dataclass(frozen=True)
class ToolCall:
    """一次工具调用请求。"""

    call_id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ToolResult:
    """一次工具调用结果；side_effect 用于中止后的补偿判断。"""

    call_id: str
    ok: bool
    content: Any = None
    error: str = ""
    side_effect: bool = False


class ToolGateway(Protocol):
    """角色工具执行网关；由组合根注入具体实现。"""

    async def execute(self, call: ToolCall, role_id: str) -> ToolResult:
        """执行一次工具调用并返回中性结果。"""
        ...


class ToolSchemaProvider(Protocol):
    """工具 schema 来源；与工具执行网关可以分开实现。"""

    def schemas(self, names=None) -> list[dict]:
        """返回工具 schema，可按角色白名单过滤。"""
        ...


# -- LLM 消息 --------------------------------------------------------------


@dataclass(frozen=True)
class Message:
    """一条 LLM 消息；角色持久历史使用独立的 HistoryEntry。"""

    role: str
    content: str
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: str | None = None


@dataclass
class LLMRequest:
    """一次模型请求：消息、温度、超时与可选原生工具 schema。"""

    messages: list[Message]
    temperature: float = 0.7
    # 总超时预算（秒）；由 agent 循环用 asyncio.wait_for 强制执行，provider 可忽略
    timeout_seconds: float | None = None
    # 原生 function calling 的工具 schema（可选）；为空则走 JSON-in-text
    tools: list[dict] | None = None


@dataclass
class LLMResponse:
    """一次模型响应：文本、模型名、用量与工具调用。"""

    text: str
    model: str = ""
    # provider 报告的 token 用量（含缓存命中信息），仅用于观测，不影响逻辑
    usage: dict = field(default_factory=dict)
    # 原生 function calling 解析出的工具调用；JSON-in-text 路径为空
    tool_calls: list[ToolCall] = field(default_factory=list)


# -- 上下文块 --------------------------------------------------------------


class StabilityTier(IntEnum):
    """稳定性层级，值越小越靠前。"""

    STATIC = 0       # 框架指令 / 世界观 / 角色卡：几乎不变
    SLOW = 1         # 长期记忆 / 关系摘要：会话间才变
    APPEND_ONLY = 2  # 对话历史：只追加、不重写
    VOLATILE = 3     # 场景感知 / 游戏状态快照：每轮变，必须在尾部


@dataclass(frozen=True)
class ContextBlock:
    """一个上下文来源渲染出的块。hash 与字数用于观测缓存命中情况。"""

    source: str
    tier: StabilityTier
    messages: tuple[Message, ...]

    @property
    def content_hash(self) -> str:
        """返回块内容的短哈希，用于观测缓存前缀。"""
        raw = "\n".join(m.role + ":" + m.content for m in self.messages)
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]

    @property
    def char_count(self) -> int:
        """返回块内全部消息的字符数。"""
        return sum(len(m.content) for m in self.messages)


# -- 角色响应 --------------------------------------------------------------


@dataclass
class RoleResponse:
    """一个角色回合的语义结果，供历史、输出层和节点效果共同使用。

    effects 是 LLM 声明的节点影响；tool_calls 是中间态，agent 循环执行后
    会把结果回填给模型再请求一次，最终响应里的 tool_calls 应为空。
    """

    say: str | None
    actions: list[Action]
    effects: list[Effect] = field(default_factory=list)
    tool_calls: list[ToolCall] = field(default_factory=list)


# -- 回合相位与结果 --------------------------------------------------------


class TurnPhase(Enum):
    """一个对话回合的阶段。粗粒度观测用，不追求覆盖每条语句。"""

    IDLE = "idle"                          # 尚未开始过回合
    BUILDING_CONTEXT = "building_context"  # 组装上下文
    REQUESTING_LLM = "requesting_llm"      # 等待 LLM 响应
    PARSING = "parsing"                    # 清洗 + 解析 + 结果转换
    READY = "ready"                        # 已生成，尚未提交给游戏
    DISPATCHING = "dispatching"            # 提交点：入历史、分发动作、存档
    COMPLETED = "completed"                # 终态：正常结束（含降级）
    ABORTED = "aborted"                    # 终态：被中止，未入历史未分发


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
    turn_id: str = ""
    turn_seq: int = 0
    intent_kind: str = REPLY
    spoke: bool = True
    metrics: dict = field(default_factory=dict)
    effects: list[Effect] = field(default_factory=list)


# -- 调度请求 --------------------------------------------------------------


@dataclass(frozen=True)
class TurnRequest:
    """RoleRuntime 交给 scheduler 的调用请求。

    trigger 是触发本回合的 effect（核心 perceive/activate 或插件 kind）；
    token 携带节点 generation，提交前用于失效校验。
    meta 是不透明工作元数据袋（priority/depth/依赖/受众），调度规则可读取。
    """

    role_id: str
    intent_kind: str
    token: TurnToken
    trigger: Effect
    meta: dict[str, Any] = field(default_factory=dict)
    enqueued_at: float = field(default_factory=time.monotonic)


# -- 表层插件接缝载荷 ------------------------------------------------------


@dataclass(frozen=True)
class PreparedTurn:
    """模型已生成、尚未提交的回合；提交前策略可改写或拒绝。"""

    role_id: str
    token: TurnToken
    intent_kind: str
    request: TurnRequest
    response: RoleResponse
    blocks: tuple[ContextBlock, ...]
    metrics: dict[str, Any]
    side_effects: tuple[ToolCall, ...] = ()


@dataclass(frozen=True)
class ActivationContext:
    """激活闸门策略看到的角色快照、触发效果与当前工作身份。"""

    role_id: str
    trigger: Effect
    role: "RoleView"
    turn_id: str = ""
    intent_kind: str = REACT
    current_request: TurnRequest | None = None


@dataclass(frozen=True)
class InitiateContext:
    """主动发起闸门策略看到的角色、目标与触发效果。"""

    role_id: str
    goal: str
    role: "RoleView"
    trigger: Effect
    intent_kind: str = INITIATE


@dataclass(frozen=True)
class ReplaceContext:
    """忙时顶替策略看到的节点状态、新触发与当前工作。

    state 是 "queued" 或 "running"；策略返回 "replace"（默认，顶替旧请求）
    或 "defer"（核心不动当前工作，插件接管触发择机重提交）。
    """

    role_id: str
    state: str
    trigger: Effect
    role: "RoleView"
    turn_id: str
    intent_kind: str
    current_request: TurnRequest | None = None
