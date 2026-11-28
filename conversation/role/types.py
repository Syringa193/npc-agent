"""角色层共享模型、跨层基础合同与角色更新注册表。

依赖方向只有上层 → 下层，role 是最内层，因此 role 与 conversation 共用的数据
合同都定义在这里，由 conversation 反向 import。按阅读顺序分节：

回合意图/身份/相位 → 历史与存档 → 消息与 LLM → 上下文块 → 上下文构建 →
工具调用 → 角色响应 → role 自产观测事件 → 回合产物 → 角色卡/策略 →
角色更新/补丁 → 钩子载荷。

RoleView 是跨层读取合同，RolePatch/RoleUpdate 是对称的写合同，RoleRecord 是共享
存档记录；全量历史走 history_snapshot，角色卡保存声明式内容与配置，
ContextPolicy/ToolPolicy 由 Role 派生。
"""

from __future__ import annotations

import copy
import hashlib
import inspect
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum, IntEnum
from typing import TYPE_CHECKING, Any, ClassVar

if TYPE_CHECKING:
    from conversation.role.role import Role

# -- 回合意图 --------------------------------------------------------------

REPLY = "reply"
REACT = "react"
INITIATE = "initiate"


# -- 回合身份与相位 --------------------------------------------------------


@dataclass(frozen=True)
class TurnToken:
    """回合身份；turn_seq 用于观测排序，generation 用于失效校验。"""

    turn_id: str
    role_id: str
    turn_seq: int
    generation: int


class TurnPhase(Enum):
    """一个对话回合的阶段。粗粒度观测用，不追求覆盖每条语句。"""

    IDLE = "idle"                          # 尚未开始过回合
    BUILDING_CONTEXT = "building_context"  # 组装上下文
    REQUESTING_LLM = "requesting_llm"      # 等待 LLM 响应
    PARSING = "parsing"                    # 清洗 + 解析 + 结果转换
    READY = "ready"                        # 已生成，尚未提交给游戏
    COMMITTING = "committing"              # 提交点：写历史与存档
    DELIVERING = "delivering"              # 交付动作/台词与节点效果
    SETTLING = "settling"                  # 收尾：关闭流、处理下一张票
    COMPLETED = "completed"                # 终态：正常结束（含降级）
    ABORTED = "aborted"                    # 终态：被中止，未入历史未分发


class RoleError(Exception):
    """角色域错误基类；插件可以派生自己的角色错误。"""


class TurnAbortedError(RoleError):
    """角色运行时或令牌失效后的协作中止异常。"""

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


class ResponseParseError(RoleError, ValueError):
    """模型输出不符合当前 ResponseParse 的格式合同。"""


# -- 历史 ------------------------------------------------------------------


@dataclass(frozen=True)
class HistoryEntry:
    """带角色内单调知识序号的中立历史记录。"""

    kind: str
    payload: dict[str, Any] = field(default_factory=dict)
    source_id: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    seq: int = 0


# -- 存档记录 --------------------------------------------------------------


ROLE_RECORD_VERSION = 7


@dataclass
class RoleRecord:
    """角色存档的纯数据记录；版本与保存时间由存档实现填写。"""

    version: int = ROLE_RECORD_VERSION
    saved_at: float | None = None
    history: list[HistoryEntry] = field(default_factory=list)


# -- 消息与模型请求/响应 ----------------------------------------------------


@dataclass(frozen=True)
class Message:
    """一条 LLM 消息；角色持久历史使用独立的 HistoryEntry。"""

    role: str
    content: str
    tool_calls: tuple["ToolCall", ...] = ()
    tool_call_id: str | None = None


@dataclass
class LLMRequest:
    """一次模型请求：消息、模型路由、采样、输出限额、超时与工具 schema。"""

    messages: list[Message]
    model: str = ""
    temperature: float = 0.7
    max_tokens: int | None = None
    # 本次模型请求的超时预算（秒）；整回合总预算尚未实现
    timeout_seconds: float | None = None
    # 原生 function calling 的工具 schema（可选）；为空则走 JSON-in-text
    tools: list[dict] | None = None
    # provider 专有请求参数；核心不解释
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class LLMResponse:
    """一次模型响应：文本、模型名、用量与工具调用。"""

    text: str
    model: str = ""
    # provider 报告的 token 用量（含缓存命中信息），仅用于观测，不影响逻辑
    usage: dict[str, Any] = field(default_factory=dict)
    # 原生 function calling 解析出的工具调用；JSON-in-text 路径为空
    tool_calls: list["ToolCall"] = field(default_factory=list)
    # provider 专有响应扩展；核心不解释
    data: dict[str, Any] = field(default_factory=dict)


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


# -- 上下文构建 ------------------------------------------------------------


@dataclass
class ContextBuild:
    """一次上下文构建结果；messages 由 blocks 顺序拼接并追加 trigger 派生。"""

    blocks: list[ContextBlock]
    trigger: tuple[Message, ...] = ()
    # 自定义上下文管线的开放元数据；核心不解释
    data: dict[str, Any] = field(default_factory=dict)

    @property
    def messages(self) -> list[Message]:
        """按块顺序拼接全部消息，并在末尾追加当前 trigger。"""
        return [
            message for block in self.blocks for message in block.messages
        ] + list(self.trigger)


# -- 工具调用 --------------------------------------------------------------


@dataclass(frozen=True)
class ToolCall:
    """一次工具调用请求。"""

    call_id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ToolResult:
    """一次只读工具调用结果；无观察载荷时 content 可以为空。"""

    call_id: str
    ok: bool
    content: Any = None
    error: str = ""


# -- 角色响应 --------------------------------------------------------------


@dataclass
class ModelResponse:
    """模型解析后的中间响应，保留声明规格、工具调用与开放数据。"""

    say: str | None
    actions: list[dict[str, Any]] = field(default_factory=list)
    effects: list[dict[str, Any]] = field(default_factory=list)
    tool_calls: list[ToolCall] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)


# -- role 自产观测事件 ------------------------------------------------------


@dataclass(frozen=True)
class TurnStarted:
    """一个回合开始执行。"""

    name: ClassVar[str] = "turn_started"
    role_id: str
    turn_id: str
    text: str
    intent_kind: str = "reply"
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
class FallbackUsed:
    """降级台词被启用，并记录具体降级原因。"""

    name: ClassVar[str] = "fallback_used"
    role_id: str
    reason: str
    say: str


@dataclass(frozen=True)
class ToolInvoked:
    """agent 循环发起了一次工具调用。"""

    name: ClassVar[str] = "tool_invoked"
    role_id: str
    turn_id: str
    call: ToolCall


@dataclass(frozen=True)
class ToolCompleted:
    """工具调用返回了结果。"""

    name: ClassVar[str] = "tool_completed"
    role_id: str
    turn_id: str
    call: ToolCall
    result: ToolResult


@dataclass(frozen=True)
class ToolRejected:
    """工具调用被策略/次数/超时拒绝；不产生游戏输出。"""

    name: ClassVar[str] = "tool_rejected"
    role_id: str
    turn_id: str
    call: ToolCall
    reason: str


# -- 回合产物 --------------------------------------------------------------


@dataclass(frozen=True)
class RuntimeCommands:
    """Role 交给 Runtime 的外部命令规格；动作与效果仍由 Runtime 解析。"""

    say: str | None = None
    actions: tuple[dict[str, Any], ...] = ()
    effects: tuple[dict[str, Any], ...] = ()
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TurnProduct:
    """一个模型回合跨层传递的完整产物。"""

    role_patch: "RolePatch"
    runtime: RuntimeCommands = field(default_factory=RuntimeCommands)
    notes: tuple[Any, ...] = ()


@dataclass
class AgentTurnOutcome:
    """RoleAgent 的回合产物；提交与交付由 Turn/OutputGateway 完成。"""

    product: TurnProduct
    model_response: ModelResponse
    blocks: list[ContextBlock]
    metrics: dict[str, Any] = field(default_factory=dict)


# -- 角色卡与派生策略 ------------------------------------------------------


@dataclass(frozen=True)
class RoleCard:
    """一个角色的稳定身份、默认对话内容与开放数据。"""

    id: str
    name: str = ""
    persona: str = ""
    goals: tuple[str, ...] = ()
    secrets: tuple[str, ...] = ()
    fallback_lines: tuple[str, ...] = ()
    context_config: dict[str, Any] = field(default_factory=dict)
    tool_config: dict[str, Any] = field(default_factory=dict)
    data: dict[str, Any] = field(default_factory=dict)
    plugin_config: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """把外部传入的列表/字典收敛成独立副本。"""
        for name in ("goals", "secrets", "fallback_lines"):
            object.__setattr__(self, name, tuple(getattr(self, name)))
        for name in ("data", "context_config", "tool_config", "plugin_config"):
            object.__setattr__(self, name, copy.deepcopy(getattr(self, name)))


@dataclass(frozen=True)
class RoleView:
    """角色跨层只读快照；由 `Role.view()` 生成。"""

    card: RoleCard
    turn_count: int

    @property
    def role_id(self) -> str:
        """角色标识；等价于 `card.id`。"""
        return self.card.id


@dataclass(frozen=True)
class ContextPolicy:
    """角色组装上下文时的通用裁剪与来源选择。"""

    max_prompt_chars: int | None = None
    allowed_sources: tuple[str, ...] | None = None
    options: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "ContextPolicy":
        """从 JSON 配置解析通用裁剪、来源白名单与开放选项。"""
        data = data or {}
        allowed = data.get("allowed_sources")
        max_chars = data.get("max_prompt_chars")
        sources: tuple[str, ...] | None
        if allowed is None:
            sources = None
        elif isinstance(allowed, str):
            sources = (allowed,)
        else:
            sources = tuple(str(s) for s in allowed)
        return cls(
            max_prompt_chars=(
                max(0, int(max_chars)) if max_chars is not None else None
            ),
            allowed_sources=sources,
            options={
                key: copy.deepcopy(value)
                for key, value in data.items()
                if key not in {"max_prompt_chars", "allowed_sources"}
            },
        )


@dataclass(frozen=True)
class ToolPolicy:
    """角色能调用的只读工具白名单与内循环约束。"""

    allowed: frozenset[str] | None = frozenset()
    max_rounds: int = 3
    timeout_seconds: float = 10.0
    # 自定义工具策略选项；核心不解释
    options: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "ToolPolicy":
        """从 JSON 配置解析白名单、内循环轮数、超时与开放选项。"""
        data = data or {}
        raw = data.get("allowed")
        allowed: frozenset[str] | None
        if raw == "*":
            allowed = None
        elif raw is None:
            allowed = frozenset()
        elif isinstance(raw, str):
            allowed = frozenset({raw})
        else:
            allowed = frozenset(str(name) for name in raw)
        known = {"allowed", "max_rounds", "timeout_seconds"}
        return cls(
            allowed=allowed,
            max_rounds=max(0, int(data.get("max_rounds", 3))),
            timeout_seconds=max(0.1, float(data.get("timeout_seconds", 10.0))),
            options={
                key: value for key, value in data.items() if key not in known
            },
        )

    def allows(self, name: str) -> bool:
        """判断工具是否在白名单内；None 表示全部允许。"""
        return self.allowed is None or name in self.allowed


# -- 角色更新与历史补丁 ----------------------------------------------------


@dataclass(frozen=True)
class RoleUpdate:
    """一条声明式角色更新；kind/data 由注册项解释。"""

    kind: str
    data: dict[str, Any] = field(default_factory=dict)


class RoleUpdateError(RoleError, ValueError):
    """声明式角色更新无法应用。"""


RoleUpdateHandler = Callable[["Role", RoleUpdate], None]


@dataclass(frozen=True)
class RolePatch:
    """Role 层的一次原子本地修改，包含历史与角色域命令。"""

    history: tuple[HistoryEntry, ...] = ()
    updates: tuple[RoleUpdate, ...] = ()


class RoleUpdateRegistry:
    """按 kind 分发声明式角色更新，未知 kind 或 handler 异常使提交失败。

    注册表属于角色提交合同；handler 在 Role.apply 的同步临界区内执行，插件
    只能注册同步更新，异步准备工作必须提前放到 ResultRouter。
    """

    def __init__(self) -> None:
        """创建空的角色更新表。"""
        self._handlers: dict[str, RoleUpdateHandler] = {}

    def register(
        self,
        kind: str,
        handler: RoleUpdateHandler,
    ) -> Callable[[], None]:
        """注册一个角色更新处理器，返回撤销函数。"""
        if not kind:
            raise ValueError("角色更新 kind 不能为空")
        previous = self._handlers.get(kind)
        self._handlers[kind] = handler

        def remove() -> None:
            """撤销本次注册并恢复旧处理器。"""
            if self._handlers.get(kind) is handler:
                if previous is None:
                    self._handlers.pop(kind, None)
                else:
                    self._handlers[kind] = previous

        return remove

    def apply_all(self, role: "Role", updates: tuple[RoleUpdate, ...]) -> None:
        """依次同步应用更新；未知 kind、异步 handler 或异常直接抛出。

        提交点不能等待协程，否则无法保证卡、历史与 seq 的整体回滚；发现异步
        handler 时关闭未等待协程，避免产生后台副作用。
        """
        for update in updates:
            handler = self._handlers.get(update.kind)
            if handler is None:
                raise RoleUpdateError(f"未知角色更新: {update.kind}")
            if inspect.iscoroutinefunction(handler):
                raise TypeError("角色更新 handler 必须同步；异步准备放在 ResultRouter")
            result = handler(role, update)
            if inspect.isawaitable(result):
                if inspect.iscoroutine(result):
                    result.close()
                raise TypeError("角色更新 handler 必须同步；异步准备放在 ResultRouter")

    def kinds(self) -> tuple[str, ...]:
        """返回排序后的全部角色更新 kind。"""
        return tuple(sorted(self._handlers))


def default_role_update_registry() -> RoleUpdateRegistry:
    """创建默认注册表，只开放角色卡白名单更新。

    其它角色域命令由装配方通过 PluginAPI.register_role_update 显式注册，
    核心不替插件预设业务更新种类。
    """
    registry = RoleUpdateRegistry()

    def update_card(role: "Role", update: RoleUpdate) -> None:
        """把更新载荷交给角色域白名单接口。"""
        role.update_card(dict(update.data))

    registry.register("update_card", update_card)
    return registry


# -- 钩子载荷 --------------------------------------------------------------


@dataclass(frozen=True)
class RoleHookContext:
    """角色钩子的回合身份：令牌与意图。"""

    token: TurnToken
    intent_kind: str

    @property
    def role_id(self) -> str:
        """当前角色标识；等价于 token.role_id。"""
        return self.token.role_id

    @property
    def turn_id(self) -> str:
        """当前回合标识。"""
        return self.token.turn_id


@dataclass(frozen=True)
class ResultRouteContext:
    """Role 层路由模型结果时可读取的完整只读上下文。"""

    token: TurnToken
    intent_kind: str
    trigger: dict[str, Any]
    role_view: RoleView
    game_view: dict[str, Any] | None
    context_build: ContextBuild
    # 自定义上下文/路由扩展；由 ContextBuild.data 透传
    data: dict[str, Any] = field(default_factory=dict)

    @property
    def role_id(self) -> str:
        """当前角色标识；等价于 token.role_id。"""
        return self.token.role_id


@dataclass(frozen=True)
class ToolCallContext:
    """`before_tool_call` 闸门载荷。"""

    role_id: str
    call: ToolCall


@dataclass(frozen=True)
class ToolExchange:
    """`after_tool_call` 转换钩子的载荷：角色、调用与结果。"""

    role_id: str
    call: ToolCall
    result: ToolResult


@dataclass(frozen=True)
class ToolLoopState:
    """工具循环继续决策载荷：当前响应与本批已完成工具。"""

    response: ModelResponse
    exchanges: tuple[ToolExchange, ...]
