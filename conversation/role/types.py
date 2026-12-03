"""角色层共享数据合同：记录、上下文、模型、工具与角色命令。

依赖方向只有上层 → 下层，role 是最内层，因此 role 与 conversation 共用的数据
合同都定义在这里，由 conversation 反向 import。接口形状在 protocols.py；
Role 的写侧实现放在 services.py。按归属分节：shared → agent → context →
provider → store → hooks → else；每节内先基础类型后复合类型，先类型后函数。

RoleView 是跨层读取合同，RolePatch 是 RoleUpdate 的原子集合；角色卡与历史
都是记录流的投影，history 也通过 RoleUpdate 表达。ContextPolicy/ToolPolicy
由 Role 派生。
"""

from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import asdict, dataclass, field, is_dataclass
from enum import Enum, IntEnum
from typing import Any, ClassVar

# -- shared -----------------------------------------------------------------


@dataclass(frozen=True)
class HistoryEntry:
    """角色交互历史条目；seq 就是对应 msg_append 的全局记录序号。"""

    kind: str
    payload: dict[str, Any] = field(default_factory=dict)
    source_id: str | None = None
    message_role: str = "system"
    turn_id: str = ""
    recorded_at: float = 0.0
    seq: int = 0
    meta: dict[str, Any] = field(default_factory=dict)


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
    """模型输出不符合当前 ResponseParser 的格式合同。"""


class RoleUpdateError(RoleError, ValueError):
    """角色更新命令无法解析或应用。"""


@dataclass(frozen=True)
class RoleCard:
    """一个角色的稳定身份、默认对话内容与开放数据。"""

    CONTENT_FIELDS: ClassVar[tuple[str, ...]] = (
        "name",
        "persona",
        "goals",
        "secrets",
        "fallback_lines",
        "data",
    )
    TUPLE_FIELDS: ClassVar[tuple[str, ...]] = (
        "goals",
        "secrets",
        "fallback_lines",
    )

    id: str
    name: str = ""
    persona: str = ""
    goals: tuple[str, ...] = ()
    secrets: tuple[str, ...] = ()
    fallback_lines: tuple[str, ...] = ()
    data: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """把外部传入的列表/字典收敛成独立副本。"""
        for name in ("goals", "secrets", "fallback_lines"):
            object.__setattr__(self, name, tuple(getattr(self, name)))
        object.__setattr__(self, "data", copy.deepcopy(self.data))


@dataclass(frozen=True)
class RoleState:
    """角色记录重放后的完整状态：card、开放 configs、历史与高水位。"""

    card: RoleCard
    configs: dict[str, Any] = field(default_factory=dict)
    history: tuple[HistoryEntry, ...] = ()
    last_seq: int = 0


@dataclass(frozen=True)
class RoleViewOptions:
    """`view()` 的可选读取范围；不传时只返回核心字段。"""

    include_history: bool = False
    history_limit: int | None = None
    history_after_seq: int = 0
    include_records: bool = False
    record_limit: int | None = None
    record_after_seq: int = 0
    record_kinds: frozenset[str] | None = None


@dataclass(frozen=True)
class RoleUpdate:
    """一条角色字段修改；field 直接对应 Role 的直属属性名。"""

    field: str
    value: Any = None

    def __post_init__(self) -> None:
        """校验字段名并隔离可变值。"""
        if not isinstance(self.field, str) or not self.field:
            raise RoleUpdateError("RoleUpdate.field 必须是非空字符串")
        object.__setattr__(self, "value", copy.deepcopy(self.value))


@dataclass(frozen=True)
class RuntimeCommands:
    """Role 交给 Runtime 的外部命令规格；动作与效果仍由 Runtime 解析。"""

    say: str | None = None
    actions: tuple[dict[str, Any], ...] = ()
    effects: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class RolePatch:
    """一次原子角色提交：若干字段级修改；历史追加也是 RoleUpdate。"""

    updates: tuple[RoleUpdate, ...] = ()

    @classmethod
    def from_card_mapping(cls, updates: dict[str, Any]) -> "RolePatch":
        """从卡字段与开放配置映射构造字段级补丁。"""
        card = {
            key: copy.deepcopy(value)
            for key, value in updates.items()
            if key in RoleCard.CONTENT_FIELDS
        }
        fields: list[RoleUpdate] = []
        if card:
            fields.append(RoleUpdate("card", card))
        if "configs" in updates:
            fields.append(RoleUpdate("configs", copy.deepcopy(updates["configs"])))
        return cls(updates=tuple(fields))

    @classmethod
    def history_append(cls, entry: HistoryEntry) -> "RolePatch":
        """构造只追加一条历史的补丁。"""
        return cls(updates=(RoleUpdate("history", entry),))


@dataclass(frozen=True)
class RoleView:
    """角色跨层只读快照；card/history 固定，configs 是开放配置袋。"""

    card: RoleCard
    configs: dict[str, Any]
    turn_count: int
    last_seq: int = 0
    history: tuple[HistoryEntry, ...] = ()
    records: tuple[Record, ...] = ()

    @property
    def role_id(self) -> str:
        """角色标识；等价于 `card.id`。"""
        return self.card.id


@dataclass(frozen=True)
class TurnProduct:
    """一个模型回合跨层传递的完整产物。"""

    role_patch: RolePatch
    runtime: RuntimeCommands = field(default_factory=RuntimeCommands)


# -- agent -----------------------------------------------------------------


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


@dataclass(frozen=True)
class ToolPolicy:
    """角色能调用的只读工具白名单与内循环约束。"""

    allowed: frozenset[str] | None = frozenset()
    max_rounds: int = 3
    max_calls_per_round: int = 8
    timeout_seconds: float = 10.0
    # 自定义工具策略选项；核心不解释
    options: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "ToolPolicy":
        """从 JSON 配置解析白名单、轮数、单批调用上限、超时与开放选项。"""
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
        known = {"allowed", "max_rounds", "max_calls_per_round", "timeout_seconds"}
        return cls(
            allowed=allowed,
            max_rounds=max(0, int(data.get("max_rounds", 3))),
            max_calls_per_round=max(
                1, int(data.get("max_calls_per_round", 8))
            ),
            timeout_seconds=max(0.1, float(data.get("timeout_seconds", 10.0))),
            options={
                key: value for key, value in data.items() if key not in known
            },
        )

    def allows(self, name: str) -> bool:
        """判断工具是否在白名单内；None 表示全部允许。"""
        return self.allowed is None or name in self.allowed


@dataclass(frozen=True)
class TurnStarted:
    """一个回合开始执行。"""

    name: ClassVar[str] = "turn_started"
    role_id: str
    turn_id: str
    text: str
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
    """工具调用产生了最终结果，包含执行失败与超时。"""

    name: ClassVar[str] = "tool_completed"
    role_id: str
    turn_id: str
    call: ToolCall
    result: ToolResult


@dataclass(frozen=True)
class ToolRejected:
    """工具调用在策略或次数上限处被拒绝，未执行工具。"""

    name: ClassVar[str] = "tool_rejected"
    role_id: str
    turn_id: str
    call: ToolCall
    reason: str


@dataclass
class ModelResponse:
    """模型解析后的中间响应，保留声明规格、工具调用与开放数据。"""

    say: str | None
    actions: list[dict[str, Any]] = field(default_factory=list)
    effects: list[dict[str, Any]] = field(default_factory=list)
    role_updates: list[RoleUpdate] = field(default_factory=list)
    tool_calls: list[ToolCall] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ResultRouteContext:
    """Role 层路由模型结果时可读取的完整只读上下文。"""

    token: TurnToken
    trigger: dict[str, Any]
    role_view: RoleView
    assembled_context: AssembledContext

    @property
    def role_id(self) -> str:
        """当前角色标识；等价于 token.role_id。"""
        return self.token.role_id


@dataclass
class AgentTurnOutcome:
    """RoleAgent 的回合产物；提交与交付由 Turn/OutputGateway 完成。"""

    product: TurnProduct
    model_response: ModelResponse
    blocks: list[ContextBlock]
    metrics: dict[str, Any] = field(default_factory=dict)


# -- context ---------------------------------------------------------------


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


@dataclass
class AssembledContext:
    """一次上下文构建结果；messages 由 blocks 顺序拼接并追加 trigger 派生。"""

    blocks: list[ContextBlock]
    trigger: tuple[Message, ...] = ()

    @property
    def messages(self) -> list[Message]:
        """按块顺序拼接全部消息，并在末尾追加当前 trigger。"""
        return [
            message for block in self.blocks for message in block.messages
        ] + list(self.trigger)


@dataclass(frozen=True)
class ContextPolicy:
    """角色组装上下文时的通用裁剪、来源选择与层内排序。"""

    max_prompt_chars: int | None = None
    allowed_sources: tuple[str, ...] | None = None
    source_order: tuple[str, ...] | None = None
    options: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "ContextPolicy":
        """从 JSON 配置解析通用裁剪、来源选择、层内顺序与开放选项。"""
        data = data or {}
        max_chars = data.get("max_prompt_chars")
        return cls(
            max_prompt_chars=(
                max(0, int(max_chars)) if max_chars is not None else None
            ),
            allowed_sources=_source_names(data.get("allowed_sources")),
            source_order=_source_names(data.get("source_order")),
            options={
                key: copy.deepcopy(value)
                for key, value in data.items()
                if key
                not in {"max_prompt_chars", "allowed_sources", "source_order"}
            },
        )


# -- provider --------------------------------------------------------------


@dataclass(frozen=True)
class Message:
    """一条 LLM 消息；角色持久历史使用独立的 HistoryEntry。"""

    role: str
    content: str
    tool_calls: tuple[ToolCall, ...] = ()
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


@dataclass(frozen=True)
class LLMRequestOptions:
    """模型请求前 hook 可调整的参数；messages 由固定上下文管线拥有。"""

    model: str = ""
    temperature: float = 0.7
    max_tokens: int | None = None
    timeout_seconds: float | None = None
    tools: list[dict] | None = None
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class LLMResponse:
    """一次模型响应：文本、模型名、用量与工具调用。"""

    text: str
    model: str = ""
    # provider 报告的 token 用量（含缓存命中信息），仅用于观测，不影响逻辑
    usage: dict[str, Any] = field(default_factory=dict)
    # 原生 function calling 解析出的工具调用；JSON-in-text 路径为空
    tool_calls: list[ToolCall] = field(default_factory=list)
    # provider 专有响应扩展；核心不解释
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class LLMStreamChunk:
    """流式响应块：文本增量或结束时的完整响应。

    provider 可以只产出文本增量，最后一个块携带完整 LLMResponse；完整响应是
    提交与记录的唯一依据，增量只用于提交前的台词投影。
    """

    text: str = ""
    response: LLMResponse | None = None


# -- store -----------------------------------------------------------------


@dataclass(frozen=True)
class Record:
    """一条有序记录；种类与内容由调用方定义，Store 不解释。"""

    seq: int
    kind: str
    data: Any


# -- hooks -----------------------------------------------------------------


@dataclass(frozen=True)
class RoleHookContext:
    """角色钩子的回合身份：只暴露回合令牌。"""

    token: TurnToken

    @property
    def role_id(self) -> str:
        """当前角色标识；等价于 token.role_id。"""
        return self.token.role_id

    @property
    def turn_id(self) -> str:
        """当前回合标识。"""
        return self.token.turn_id


@dataclass(frozen=True)
class ToolCallContext:
    """`before_tool_call` 闸门载荷；call 是隔离快照，不能改写待执行调用。"""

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


# -- else -------------------------------------------------------------------


def trigger_text(payload: dict[str, Any]) -> str:
    """把开放触发载荷渲染成文本；优先 text/goal，其余字段作为 JSON 附后。"""
    text = ""
    for key in ("text", "goal"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            text = value
            break
    extra = {
        key: value
        for key, value in payload.items()
        if key not in {"text", "goal"}
    }
    if not extra:
        return text
    rendered = json.dumps(extra, ensure_ascii=False, sort_keys=True, default=str)
    return f"{text}\n{rendered}" if text else rendered


def _source_names(value: Any) -> tuple[str, ...] | None:
    """把单个名称或数组归一化为去重且保序的来源名列表。"""
    if value is None:
        return None
    raw = (value,) if isinstance(value, str) else tuple(value)
    names: list[str] = []
    for item in raw:
        name = str(item)
        if name and name not in names:
            names.append(name)
    return tuple(names)


def strip_code_fence(raw: str) -> str:
    """剥掉 markdown 代码围栏，容忍本地模型常见的 JSON 包裹。"""
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1]
        if text.rstrip().endswith("```"):
            text = text.rstrip()[:-3]
    return text.strip()


def to_jsonable(value: Any) -> Any:
    """把常见 Python 值转换成 JSON 兼容副本，未知对象保留 repr。"""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Enum):
        return to_jsonable(value.value)
    if is_dataclass(value) and not isinstance(value, type):
        return to_jsonable(asdict(value))
    if isinstance(value, dict):
        return {str(key): to_jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [to_jsonable(item) for item in value]
    return repr(value)
