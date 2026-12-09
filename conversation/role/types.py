"""角色层共享数据合同：记录、上下文、模型、工具与角色命令。

依赖方向只有上层 → 下层，role 是最内层，因此 role 与 conversation 共用的数据
合同都定义在这里，由 conversation 反向 import。接口形状在 protocols.py；
Role 的写侧实现放在 services.py。按归属分节：shared → role → agent → context →
provider → store → hooks → else；shared 是跨子域基础（历史、回合身份、错误、
信任），role 是角色聚合与读写/产物合同；每节内先基础类型后复合类型，先类型后
函数。

RoleView 是跨层读取合同，RolePatch 是 RoleUpdate 的原子集合；角色卡与历史
都是记录流的投影，history 也通过 RoleUpdate 表达。ContextPolicy/ToolPolicy
由 Role 派生。
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field, is_dataclass
from enum import Enum, IntEnum
from functools import lru_cache
from typing import Any, ClassVar

# -- shared -----------------------------------------------------------------

HISTORY_LANES = ("system", "user", "assistant", "tool")
HISTORY_RELATIONS = ("self", "direct", "observer")


class TrustLevel(str, Enum):
    """上下文来源的信任级别；非 SYSTEM 内容会在渲染时加数据边界标记。"""

    SYSTEM = "system"
    GAME = "game"
    AGENT = "agent"
    UNTRUSTED = "untrusted"


@dataclass(frozen=True)
class HistoryObservation:
    """投递层交给角色 history 的中性感知事件。

    event_kind 描述发生了什么，modality 描述通过哪种感官感知，relation 是
    目标角色与事件的关系。History 在写入时把它渲染成角色视角条目；本对象
    不进入 Store，也不携带 provider 的 message role。
    """

    event_kind: str
    content: Any = field(default_factory=dict)
    modality: str = "system"
    relation: str = "direct"
    identified: bool = True
    source_id: str | None = None
    source_kind: str = "game"
    trust: TrustLevel = TrustLevel.UNTRUSTED
    turn_id: str = ""
    step: int = 0
    event_id: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """收敛来源、信任与开放内容，并校验固定关系枚举。"""
        relation = str(self.relation or "direct")
        if relation not in HISTORY_RELATIONS:
            raise ValueError(f"HistoryObservation.relation 非法: {relation}")
        set_frozen_fields(
            self,
            event_kind=str(self.event_kind or "message"),
            modality=str(self.modality or "system"),
            relation=relation,
            identified=bool(self.identified),
            source_id=str(self.source_id) if self.source_id else None,
            source_kind=str(self.source_kind or "game"),
            trust=_coerce_trust(self.trust),
            step=max(0, int(self.step)),
            event_id=str(self.event_id or ""),
            content=copy.deepcopy(self.content),
            meta=copy.deepcopy(self.meta),
        )


@dataclass(frozen=True)
class HistoryEntry:
    """角色视角下的已渲染历史条目；seq 对应 msg_append 的全局记录序号。

    payload 保存渲染后的内容（通常是 {"text": ...}），text 只是它的只读投影，
    不另存第二份。lane/relation 由渲染器在写入时决定；context 只负责组装，
    不再根据 kind/source 重新判断 user/system。
    """

    kind: str
    payload: dict[str, Any] = field(default_factory=dict)
    source_id: str | None = None
    turn_id: str = ""
    recorded_at: float = 0.0
    seq: int = 0
    lane: str = ""
    trust: TrustLevel = TrustLevel.UNTRUSTED
    relation: str = ""
    step: int = 0
    event_id: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """收敛并校验 lane/relation，隔离 payload/meta 的嵌套可变值。"""
        kind = str(self.kind or "message")
        relation = str(self.relation or "observer")
        lane = str(self.lane or "")
        if relation not in HISTORY_RELATIONS:
            raise ValueError(f"HistoryEntry.relation 非法: {relation}")
        if not lane:
            if relation == "self":
                lane = "assistant"
            elif kind in {"speech", "message"}:
                lane = "user"
            else:
                lane = "system"
        if lane not in HISTORY_LANES:
            raise ValueError(f"HistoryEntry.lane 非法: {lane}")
        set_frozen_fields(
            self,
            kind=kind,
            relation=relation,
            lane=lane,
            payload=copy.deepcopy(dict(self.payload or {})),
            meta=copy.deepcopy(dict(self.meta or {})),
            source_id=str(self.source_id) if self.source_id else None,
            trust=_coerce_trust(self.trust),
            step=max(0, int(self.step)),
            event_id=str(self.event_id or ""),
        )

    @property
    def text(self) -> str:
        """返回已渲染文本；payload 没有 text 时回退到 JSON 投影。"""
        value = self.payload.get("text")
        if value is not None:
            return str(value)
        return trigger_text(self.payload)


@dataclass(frozen=True)
class TurnToken:
    """回合身份；turn_seq 用于观测排序，generation 用于失效校验。

    trace_id 由触发 effect 的 meta 带出，只用于把同一因果链上的输入、回合、
    动作、效果与派生任务关联起来；为空时仍可只靠 turn_id 追踪。
    """

    turn_id: str
    role_id: str
    turn_seq: int
    generation: int
    trace_id: str = ""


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
    ABORTED = "aborted"                    # 终态：被中止；已流出台词可能按部分 step 入历史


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


# -- role -------------------------------------------------------------------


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
    PATCHABLE_FIELDS: ClassVar[tuple[str, ...]] = CONTENT_FIELDS + ("configs",)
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
        set_frozen_fields(
            self,
            **{
                name: _tuple_field(getattr(self, name))
                for name in self.TUPLE_FIELDS
            },
            data=copy.deepcopy(self.data),
        )


@dataclass(frozen=True)
class RoleState:
    """角色记录重放后的完整状态：card、开放 configs、历史与高水位。"""

    card: RoleCard
    configs: dict[str, Any] = field(default_factory=dict)
    history: tuple[HistoryEntry, ...] = ()
    last_seq: int = 0


@dataclass(frozen=True)
class RoleViewOptions:
    """`view()` 的可选历史读取范围；不传时只返回核心字段。"""

    include_history: bool = False
    history_limit: int | None = None
    history_after_seq: int = 0


@dataclass(frozen=True, kw_only=True)
class RoleView:
    """角色跨层只读快照；configs 是开放配置袋，speech_count 只数自身发言。

    构造统一使用关键字，避免字段顺序演进时位置参数静默改义。
    """

    card: RoleCard
    configs: dict[str, Any]
    speech_count: int
    last_seq: int = 0
    history: tuple[HistoryEntry, ...] = ()

    @property
    def role_id(self) -> str:
        """角色标识；等价于 `card.id`。"""
        return self.card.id


@dataclass(frozen=True)
class RoleUpdate:
    """一条角色字段修改；field 直接对应 Role 的直属属性名。"""

    field: str
    value: Any = None

    def __post_init__(self) -> None:
        """校验字段名并隔离可变值。"""
        if not isinstance(self.field, str) or not self.field:
            raise RoleUpdateError("RoleUpdate.field 必须是非空字符串")
        set_frozen_fields(self, value=copy.deepcopy(self.value))


class RoleWriter(str, Enum):
    """角色字段写入来源；边界按来源决定可写的字段路径。"""

    MODEL = "model"
    PLUGIN = "plugin"
    HOST = "host"
    INTERNAL = "internal"


@dataclass(frozen=True)
class RoleWritePolicy:
    """按写入来源限定角色字段路径。

    路径是 `field` 或 `field.key`：`card.data` 只允许卡的 data 字段，
    `card.*` 允许全部卡内容字段，`configs` 允许整个开放配置袋，
    `configs.tool` 只允许该配置键；`history` 表示历史追加。`host=None`
    表示宿主不受限制。模型更新按此策略过滤；插件/宿主/内部写入越界时
    直接拒绝，不静默丢弃。
    """

    model: frozenset[str] = frozenset({"card.data"})
    plugin: frozenset[str] = frozenset({"card.*", "configs", "history"})
    host: frozenset[str] | None = None
    internal: frozenset[str] = frozenset({"history"})

    def filter_update(
        self, writer: RoleWriter, update: RoleUpdate
    ) -> RoleUpdate | None:
        """按来源过滤一条更新；返回 None 表示该更新完全越界。"""
        allowed = self._allowed_for(writer)
        if allowed is None:
            return update
        field = update.field
        value = update.value
        if field == "card":
            if isinstance(value, RoleCard):
                if self._path_allowed(allowed, "card") or all(
                    self._path_allowed(allowed, f"card.{name}")
                    for name in RoleCard.CONTENT_FIELDS
                ):
                    return update
                return None
            if not isinstance(value, dict):
                return update if self._path_allowed(allowed, field) else None
            if self._path_allowed(allowed, field):
                return update
            kept = {
                key: item
                for key, item in value.items()
                if self._path_allowed(allowed, f"card.{key}")
            }
            return RoleUpdate("card", kept) if kept else None
        if field == "configs" and isinstance(value, dict):
            if self._path_allowed(allowed, field):
                return update
            kept = {
                key: item
                for key, item in value.items()
                if self._path_allowed(allowed, f"configs.{key}")
            }
            return RoleUpdate("configs", kept) if kept else None
        return update if self._path_allowed(allowed, field) else None

    def filter_model_updates(
        self, updates: tuple[RoleUpdate, ...] | list[RoleUpdate]
    ) -> tuple[list[RoleUpdate], tuple[str, ...]]:
        """过滤模型更新并返回保留项与被拒绝的字段路径。

        部分保留的 card/configs 映射会给出具体子路径（如 card.goals），
        避免调用方把“部分拒绝”误读成整张卡被拒。
        """
        accepted: list[RoleUpdate] = []
        rejected: list[str] = []
        for update in updates:
            filtered = self.filter_update(RoleWriter.MODEL, update)
            if filtered is None:
                rejected.extend(self._rejected_paths(update))
            else:
                accepted.append(filtered)
                if filtered != update:
                    rejected.extend(
                        self._rejected_paths(update, filtered)
                    )
        return accepted, tuple(rejected)

    @staticmethod
    def _rejected_paths(
        update: RoleUpdate, filtered: RoleUpdate | None = None
    ) -> tuple[str, ...]:
        """列出被拒字段路径；card/configs 映射按未保留键展开。"""
        if update.field in {"card", "configs"} and isinstance(
            update.value, dict
        ):
            kept = (
                filtered.value
                if filtered is not None
                and isinstance(filtered.value, dict)
                else {}
            )
            paths = tuple(
                f"{update.field}.{key}"
                for key in update.value
                if key not in kept
            )
            return paths or (update.field,)
        return (update.field,)

    def _allowed_for(self, writer: RoleWriter) -> frozenset[str] | None:
        """返回来源对应的允许路径集合；None 表示不限制。"""
        if writer is RoleWriter.MODEL:
            return self.model
        if writer is RoleWriter.PLUGIN:
            return self.plugin
        if writer is RoleWriter.INTERNAL:
            return self.internal
        return self.host

    @staticmethod
    def _path_allowed(allowed: frozenset[str], path: str) -> bool:
        """判断路径是否命中精确项、`*` 或 `prefix.*` 通配。"""
        if path in allowed or "*" in allowed:
            return True
        return any(
            item.endswith(".*") and path.startswith(item[:-1])
            for item in allowed
        )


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

    def history_entries(self) -> tuple[HistoryEntry, ...]:
        """返回补丁中按顺序出现的全部历史条目。"""
        entries: list[HistoryEntry] = []
        for update in self.updates:
            if update.field != "history":
                continue
            value = update.value
            if isinstance(value, HistoryEntry):
                entries.append(value)
            elif isinstance(value, (list, tuple)):
                entries.extend(
                    entry for entry in value if isinstance(entry, HistoryEntry)
                )
        return tuple(entries)


@dataclass(frozen=True)
class StepCommands:
    """一个 step 交给 Runtime 的对外命令规格；动作与效果仍由 Runtime 解析。"""

    say: str | None = None
    actions: tuple[dict[str, Any], ...] = ()
    effects: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class StepProduct:
    """一个 step 跨层传递的完整产物：角色补丁与 Runtime 命令。"""

    role_patch: RolePatch
    commands: StepCommands = field(default_factory=StepCommands)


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

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "ToolPolicy":
        """从 JSON 配置解析白名单、轮数、单批调用上限与超时。"""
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
        return cls(
            allowed=allowed,
            max_rounds=max(0, int(data.get("max_rounds", 3))),
            max_calls_per_round=max(
                1, int(data.get("max_calls_per_round", 8))
            ),
            timeout_seconds=max(0.1, float(data.get("timeout_seconds", 10.0))),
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
    """上下文组装完成。blocks 带 hash/字数，plan 提供逐项 token 统计。"""

    name: ClassVar[str] = "context_built"
    role_id: str
    blocks: tuple[ContextBlock, ...]
    message_count: int
    char_count: int
    plan: tuple[ContextPlanItem, ...] = ()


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


@dataclass(frozen=True)
class RoleUpdateRejected:
    """模型角色更新在写入边界被拒绝；被拒字段不会进入提交。"""

    name: ClassVar[str] = "role_update_rejected"
    role_id: str
    turn_id: str
    fields: tuple[str, ...]
    reason: str = "write_policy"


@dataclass
class ParsedResponse:
    """模型解析后的中间响应，保留声明规格、工具调用与开放数据。"""

    say: str | None
    actions: list[dict[str, Any]] = field(default_factory=list)
    effects: list[dict[str, Any]] = field(default_factory=list)
    role_updates: list[RoleUpdate] = field(default_factory=list)
    tool_calls: list[ToolCall] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)


class StepDecision(str, Enum):
    """一个已解析响应在提交后的走向：继续本 Turn 或在此停下。"""

    CONTINUE = "continue"
    STOP = "stop"


@dataclass(frozen=True)
class StepMetrics:
    """一个 step 的模型观测：provider 用量、模型名与请求/解析耗时。

    step 是独立提交/交付单位，用量也按 step 记录；中止回合中已提交的 step
    仍有自己的用量账目，不依赖回合终态。
    """

    usage: dict[str, Any] = field(default_factory=dict)
    model: str = ""
    request_ms: float = 0.0
    parse_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        """导出为 step 指标字典，嵌套用量深拷贝。"""
        return {
            "usage": copy.deepcopy(self.usage),
            "model": self.model,
            "request_ms": self.request_ms,
            "parse_ms": self.parse_ms,
        }


@dataclass(frozen=True)
class ResultRoutingContext:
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
    """RoleAgent 的回合产物；逐 step 提交与交付已由 Turn 完成。

    只携带回合级汇总（最终响应、指标、知识水位与上下文版本）；每个 step 的
    历史/命令在生成期间已经提交，不再随产物重复携带。
    """

    model_response: ParsedResponse
    metrics: dict[str, Any] = field(default_factory=dict)
    knowledge_upto: int = 0
    context_version: tuple = ()


# -- context ---------------------------------------------------------------


class StabilityTier(IntEnum):
    """稳定性层级，值越小越靠前。"""

    STATIC = 0       # 框架指令 / 世界观 / 角色卡：几乎不变
    SLOW = 1         # 长期记忆 / 关系摘要：会话间才变
    APPEND_ONLY = 2  # 对话历史：只追加、不重写
    VOLATILE = 3     # 场景感知 / 游戏状态快照：每轮变，必须在尾部


CONTEXT_POSITIONS = frozenset(
    {"tier", "before_history", "after_history", "in_chat"}
)


@dataclass(frozen=True)
class ContextBlock:
    """一个上下文来源渲染出的块。hash 与字数用于观测缓存命中情况。"""

    source: str
    tier: StabilityTier
    messages: tuple[Message, ...]
    trust: TrustLevel = TrustLevel.SYSTEM
    position: str = "tier"
    depth: int = 0
    mandatory: bool = True

    def __post_init__(self) -> None:
        """收敛位置/深度/必选标记，非法位置回退普通层内排序。"""
        position = str(self.position or "tier").lower()
        object.__setattr__(
            self,
            "position",
            position if position in CONTEXT_POSITIONS else "tier",
        )
        object.__setattr__(self, "depth", max(0, int(self.depth)))
        object.__setattr__(self, "mandatory", bool(self.mandatory))

    @property
    def content_hash(self) -> str:
        """返回块内容与注入位置的短哈希，用于观测缓存前缀。"""
        raw = (
            self.trust.value
            + "\n"
            + self.position
            + ":"
            + str(self.depth)
            + "\n"
            + "\n".join(m.role + ":" + m.content for m in self.messages)
        )
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]

    @property
    def char_count(self) -> int:
        """返回块内全部消息的字符数。"""
        return sum(len(m.content) for m in self.messages)


@dataclass(frozen=True)
class ContextPlanItem:
    """一条上下文计划项：来源、注入位置、预算属性与 token 统计。"""

    source: str
    tier: StabilityTier
    position: str = "tier"
    depth: int = 0
    mandatory: bool = True
    tokens: int = 0
    dropped: bool = False


@dataclass
class AssembledContext:
    """一次上下文构建结果；messages 由 blocks 与注入位置共同派生。"""

    blocks: list[ContextBlock]
    trigger: tuple[Message, ...] = ()
    plan: tuple[ContextPlanItem, ...] = ()

    @property
    def messages(self) -> list[Message]:
        """按块顺序拼接消息，并应用历史前后的绝对/深度注入。"""
        history_block = next(
            (
                block
                for block in self.blocks
                if block.tier == StabilityTier.APPEND_ONLY
                and block.position == "tier"
            ),
            None,
        )
        before = [
            block for block in self.blocks
            if block.position == "before_history"
        ]
        after = [
            block for block in self.blocks
            if block.position == "after_history"
        ]
        in_chat = [
            block for block in self.blocks
            if block.position == "in_chat"
        ]
        if history_block is None:
            messages: list[Message] = []
            for block in before:
                messages.extend(block.messages)
            for block in self.blocks:
                if block.position == "tier":
                    messages.extend(block.messages)
            for block in in_chat:
                messages.extend(block.messages)
            for block in after:
                messages.extend(block.messages)
            return messages + list(self.trigger)
        history = list(history_block.messages)
        spliced = self._splice_history(history, in_chat)
        messages: list[Message] = []
        for block in self.blocks:
            if block is history_block:
                messages.extend(
                    message
                    for injected in before
                    for message in injected.messages
                )
                messages.extend(spliced)
                messages.extend(
                    message
                    for injected in after
                    for message in injected.messages
                )
                continue
            if block.position != "tier":
                continue
            messages.extend(block.messages)
        return messages + list(self.trigger)

    @staticmethod
    def _splice_history(
        history: list[Message], injections: list[ContextBlock]
    ) -> list[Message]:
        """按 depth 从尾部插入历史；同位置保持块声明顺序。"""
        if not injections:
            return list(history)
        buckets: dict[int, list[Message]] = {}
        for block in injections:
            index = max(0, len(history) - min(block.depth, len(history)))
            buckets.setdefault(index, []).extend(block.messages)
        result: list[Message] = []
        for index in range(len(history) + 1):
            result.extend(buckets.get(index, ()))
            if index < len(history):
                result.append(history[index])
        return result


@dataclass(frozen=True)
class ContextPolicy:
    """角色组装上下文时的通用裁剪、来源选择、层内排序与刷新/压缩上限。"""

    max_prompt_chars: int | None = None
    max_prompt_tokens: int | None = None
    allowed_sources: tuple[str, ...] | None = None
    source_order: tuple[str, ...] | None = None
    max_refresh_rounds: int = 2
    compact_trigger: float = 0.82
    compact_keep_recent: float = 0.15
    options: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "ContextPolicy":
        """从 JSON 配置解析通用裁剪、来源选择、层内顺序与刷新上限。"""
        data = data or {}
        max_chars = data.get("max_prompt_chars")
        max_tokens = data.get("max_prompt_tokens")
        max_refresh = data.get("max_refresh_rounds", 2)
        try:
            max_refresh_value = max(0, int(max_refresh))
        except (TypeError, ValueError):
            max_refresh_value = 2
        try:
            trigger = min(1.0, max(0.0, float(data.get("compact_trigger", 0.82))))
        except (TypeError, ValueError):
            trigger = 0.82
        try:
            keep_recent = min(
                0.3, max(0.0, float(data.get("compact_keep_recent", 0.15)))
            )
        except (TypeError, ValueError):
            keep_recent = 0.15
        try:
            chars_value = (
                max(0, int(max_chars)) if max_chars is not None else None
            )
        except (TypeError, ValueError):
            chars_value = None
        try:
            tokens_value = (
                max(0, int(max_tokens)) if max_tokens is not None else None
            )
        except (TypeError, ValueError):
            tokens_value = None
        return cls(
            max_prompt_chars=chars_value,
            max_prompt_tokens=tokens_value,
            allowed_sources=_source_names(data.get("allowed_sources")),
            source_order=_source_names(data.get("source_order")),
            max_refresh_rounds=max_refresh_value,
            compact_trigger=trigger,
            compact_keep_recent=keep_recent,
            options={
                key: copy.deepcopy(value)
                for key, value in data.items()
                if key
                not in {
                    "max_prompt_chars",
                    "max_prompt_tokens",
                    "allowed_sources",
                    "source_order",
                    "max_refresh_rounds",
                    "compact_trigger",
                    "compact_keep_recent",
                }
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


@dataclass(frozen=True)
class ProviderCapabilities:
    """Provider 可选声明的能力与模型预算；未声明时按未知处理。"""

    model: str = ""
    modalities: frozenset[str] = frozenset({"text"})
    context_window: int | None = None

    def supports(self, modality: str) -> bool:
        """判断 provider 是否声明支持某类输入或工具调用。"""
        return modality in self.modalities


@dataclass
class LLMRequest:
    """一次模型请求：消息、模型路由、采样、输出限额、超时与工具 schema。"""

    messages: list[Message]
    model: str = ""
    temperature: float = 0.7
    max_tokens: int | None = None
    # 本次模型请求的超时预算（秒）；系统处理预算由 runtime 的
    # processing_timeout_seconds 单独控制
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
    """一次模型响应：文本、模型名、结束原因、用量与工具调用。"""

    text: str
    model: str = ""
    # provider 归一化的结束原因；length/max_tokens 表示响应被截断
    stop_reason: str = ""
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


class RecordCategory(Enum):
    """记录用途分类：STATE 参与恢复，AUDIT 只泛读，DERIVED 可重建。"""

    STATE = "state"
    AUDIT = "audit"
    DERIVED = "derived"


@dataclass(frozen=True)
class RecordKindSpec:
    """一个记录 kind 的配对声明：域、分类、写入口与读取方。"""

    kind: str
    domain: str
    category: RecordCategory
    writer: str
    reader: str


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

    response: ParsedResponse
    exchanges: tuple[ToolExchange, ...]


# -- else -------------------------------------------------------------------


def set_frozen_fields(obj: object, **values: Any) -> None:
    """集中写入 frozen dataclass 的归一化字段；未知字段立即报错。"""
    fields = getattr(obj, "__dataclass_fields__", {})
    for name, value in values.items():
        if name not in fields:
            raise AttributeError(
                f"{type(obj).__name__} 没有字段 {name}"
            )
        object.__setattr__(obj, name, value)


def is_assistant_speech(entry: HistoryEntry) -> bool:
    """判断历史条目是否是角色自己的已提交发言。"""
    return entry.lane == "assistant" and entry.kind == "speech"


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
    if isinstance(value, (list, tuple)):
        return [to_jsonable(item) for item in value]
    if isinstance(value, (set, frozenset)):
        # 集合无序；按规范化 JSON 排序保证存档字节跨进程可复现。
        return sorted(
            (to_jsonable(item) for item in value),
            key=lambda item: json.dumps(
                item, ensure_ascii=False, sort_keys=True, default=str
            ),
        )
    return repr(value)


def _coerce_trust(value: TrustLevel | str) -> TrustLevel:
    """把外部字符串信任级别收敛为枚举；非法值按 UNTRUSTED 处理。"""
    if isinstance(value, TrustLevel):
        return value
    try:
        return TrustLevel(str(value))
    except (TypeError, ValueError):
        return TrustLevel.UNTRUSTED


def _tuple_field(value: Any) -> tuple:
    """收敛卡元组字段；裸字符串按单个元素处理，不逐字符拆分。"""
    if isinstance(value, str):
        return (value,) if value else ()
    return tuple(value)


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


_CJK_START = 0x2E80
_CJK_END = 0x9FFF
_EMOJI_START = 0x1F300
_EMOJI_END = 0x1FAFF
_SYMBOL_START = 0x2600
_SYMBOL_END = 0x27BF


@lru_cache(maxsize=256)
def _class_counts(text: str) -> tuple[int, int, int]:
    """统计 CJK、emoji 与其它字符数量；同一文本在多次构建间复用。"""
    cjk = 0
    emoji = 0
    other = 0
    for char in text:
        code = ord(char)
        if (
            _EMOJI_START <= code <= _EMOJI_END
            or _SYMBOL_START <= code <= _SYMBOL_END
        ):
            emoji += 1
        elif _CJK_START <= code <= _CJK_END:
            cjk += 1
        else:
            other += 1
    return cjk, emoji, other


class HeuristicTokenCounter:
    """按字符类型估算 token：中文 0.6、其他 0.3、emoji 2。"""

    def __init__(
        self,
        *,
        cjk_ratio: float = 0.6,
        other_ratio: float = 0.3,
        emoji_tokens: float = 2.0,
    ) -> None:
        """保存三类字符的估算权重。"""
        self._cjk = max(0.0, float(cjk_ratio))
        self._other = max(0.0, float(other_ratio))
        self._emoji = max(0.0, float(emoji_tokens))

    def estimate(self, text: str) -> int:
        """估算一段文本的 token 数，至少为 1。"""
        if not text:
            return 0
        cjk, emoji, other = _class_counts(text)
        total = cjk * self._cjk + emoji * self._emoji + other * self._other
        return max(1, int(math.ceil(total)))

    def estimate_messages(self, messages: Iterable[Message]) -> int:
        """估算消息列表的 token 数，并加固定消息开销。"""
        total = 0
        for message in messages:
            total += self.estimate(message.content) + 4
            if message.tool_calls:
                total += 8 * len(message.tool_calls)
        return total


def truncate_text_to_tokens(
    text: str, max_tokens: int, counter: "HeuristicTokenCounter"
) -> str:
    """按 token 预算截取文本头部；预算非正时返回空串。"""
    if max_tokens <= 0 or not text:
        return ""
    if counter.estimate(text) <= max_tokens:
        return text
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if counter.estimate(text[:middle]) <= max_tokens:
            low = middle
        else:
            high = middle - 1
    return text[:low]
