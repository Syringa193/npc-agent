"""角色层接口总入口：能力协议与内部协作端口。

所有接口形状集中在这里；具体实现仍留在 context、provider、store、agent、
hooks 子文件夹。数据合同与命令类型在 types.py，Role 的写侧实现放在
services.py。按归属分节：shared → agent → context → provider → store → hooks →
else；每节内先基础接口后组合接口，先类型后函数。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
from typing import Any, Protocol

from conversation.role.types import (
    AssembledContext,
    ContextBlock,
    ContextPolicy,
    HistoryEntry,
    HistoryObservation,
    LLMRequest,
    LLMRequestOptions,
    LLMResponse,
    LLMStreamChunk,
    Message,
    ModelResponse,
    Record,
    ResultRouteContext,
    RoleCard,
    RoleHookContext,
    RoleState,
    RoleUpdate,
    StabilityTier,
    ToolCall,
    ToolCallContext,
    ToolExchange,
    ToolLoopState,
    ToolResult,
    TurnPhase,
    TurnProduct,
    TurnToken,
    TrustLevel,
)

# -- shared -----------------------------------------------------------------


class EventSink(ABC):
    """角色回合向外发布只读观测事实的最小出口。"""

    @abstractmethod
    async def emit(self, event: object) -> None:
        """广播一条已发生的事实。"""
        ...


# -- agent -----------------------------------------------------------------


class HistoryRendererPort(Protocol):
    """把中性感知事件渲染成角色视角历史条目的窄接口。"""

    def render(self, observation: HistoryObservation) -> HistoryEntry:
        """返回已经决定 lane/text/trust 的历史条目。"""
        ...


class SayProjector(Protocol):
    """从原始模型输出增量中投影可显示台词的窄接口。"""

    def feed(self, delta: str) -> str:
        """追加一段原始输出，返回本次可安全投影的台词增量。"""
        ...


class SayDeltaPort(Protocol):
    """提交前的台词增量投影端口；输出失败不得阻断模型生成。"""

    async def say_delta(self, text: str) -> None:
        """把一段已解析的台词增量交给外部呈现。"""
        ...


class ResponseParser(ABC):
    """模型格式合同：同时拥有输出 schema、原始响应解析与可选增量投影。"""

    @abstractmethod
    def schema(self, tools: list[dict]) -> dict:
        """返回与 parse 一致的模型输出 JSON schema。"""
        ...

    @abstractmethod
    def parse(
        self, raw: str, native_calls: tuple[ToolCall, ...] = ()
    ) -> ModelResponse:
        """把原始文本与原生工具调用解析为模型中间响应。"""
        ...

    def stream_projection(self) -> SayProjector | None:
        """返回本次请求的增量台词投影器；默认不提供。"""
        return None


class ToolGateway(ABC):
    """角色只读工具网关：schema 声明与执行必须来自同一注册表。"""

    @abstractmethod
    async def execute(self, call: ToolCall, role_id: str) -> ToolResult | None:
        """执行一次只读工具调用；没有观察信息时允许返回 None。"""
        ...

    @abstractmethod
    def schemas(
        self, names: Iterable[str] | None = None
    ) -> list[dict[str, Any]]:
        """返回工具 schema，可按角色白名单过滤。"""
        ...


class AgentTurnHost(ABC):
    """RoleAgent 执行一个回合所需的最小角色运行时能力。"""

    @property
    @abstractmethod
    def phase(self) -> TurnPhase:
        """当前回合的观测相位。"""
        ...

    @property
    @abstractmethod
    def current_token(self) -> TurnToken | None:
        """活跃回合身份；没有活跃回合时为 None。"""
        ...

    @abstractmethod
    def advance_phase(self, phase: TurnPhase) -> None:
        """上报本回合的观测相位。"""
        ...

    @abstractmethod
    def raise_if_aborted(self) -> None:
        """若回合已中止则抛出协作中止异常。"""
        ...

    @abstractmethod
    def raise_if_token_invalid(self, token: TurnToken) -> None:
        """若令牌已被新激活取代则抛出失效异常。"""
        ...

    def refresh_trigger(self) -> dict:
        """返回下一次请求使用的触发载荷；默认不刷新。"""
        return {}

    def state_version(self) -> tuple:
        """返回下一次请求前的上下文版本；默认无版本。"""
        return ()

    async def commit_step(
        self,
        product: TurnProduct,
        *,
        blocks: tuple[ContextBlock, ...] | list[ContextBlock],
        context_version: tuple,
        knowledge_upto: int = 0,
        metrics: dict[str, Any] | None = None,
        has_tools: bool = False,
    ) -> bool:
        """提交并交付一个 step；返回 False 表示本步因世界视图过期而停下。

        默认实现不做逐 step 提交（只返回 True 让循环继续），供最小测试宿主
        使用；真实宿主必须覆盖本方法，否则多 step 回合只有最终产物被提交。
        """
        return True

    def record_tool_exchange(self, exchange: ToolExchange) -> None:
        """登记一次工具交换，供回合收尾写入历史；默认不保存。"""
        return None


class ResultRouter(ABC):
    """结果路由合同：决定本地修改与交给 Runtime 的命令。"""

    @abstractmethod
    def route(
        self, context: ResultRouteContext, response: ModelResponse
    ) -> TurnProduct | Awaitable[TurnProduct]:
        """返回 RolePatch 与 RuntimeCommands 组成的完整回合产物。"""
        ...


# -- context ---------------------------------------------------------------


class ContextRolePort(ABC):
    """上下文组装需要的只读角色表面。"""

    @property
    @abstractmethod
    def id(self) -> str:
        """角色唯一标识。"""
        ...

    @property
    @abstractmethod
    def card(self) -> RoleCard:
        """当前角色卡只读视图。"""
        ...

    @property
    @abstractmethod
    def context_policy(self) -> ContextPolicy:
        """按当前角色策略派生的上下文策略。"""
        ...

    @abstractmethod
    def history_snapshot(
        self, limit: int | None = None
    ) -> tuple[HistoryEntry, ...]:
        """返回独立历史快照；上下文与记忆只通过快照读取。"""
        ...

    @abstractmethod
    def response_schema(self) -> dict:
        """返回当前角色模型输出协议 schema。"""
        ...


class ContextContributor(ABC):
    """按稳定性层级渲染消息的上下文来源。

    order 可选；未声明或为 None 时排在该层最后。显式 order 与策略级
    source_order 只影响层内顺序，不能跨 tier。
    """

    source: str
    tier: StabilityTier
    trust: TrustLevel = TrustLevel.SYSTEM
    order: int | None = None

    @abstractmethod
    def render(
        self,
        role: ContextRolePort,
        trigger: dict,
    ) -> list[Message]:
        """返回本来源生成的消息；无内容时返回空列表。"""
        ...


class ContextProtocol(Protocol):
    """可替换上下文管线：构建、临时块与显式压缩。"""

    def build(
        self,
        role: ContextRolePort,
        trigger: dict,
        message_role: str = "system",
        *,
        history_exclude_seq: int = 0,
    ) -> AssembledContext:
        """构建当前回合的上下文；必须保留 trigger。"""
        ...

    def add_block(
        self, build: AssembledContext, block: ContextBlock
    ) -> AssembledContext:
        """返回追加临时块后的新构建结果，不改变 Context 自身状态。"""
        ...

    async def compact(
        self,
        build: AssembledContext,
        *,
        max_prompt_chars: int | None,
        max_prompt_tokens: int | None = None,
        compact_trigger: float = 0.82,
        compact_keep_recent: float = 0.15,
        options: dict,
    ) -> AssembledContext:
        """在显式压缩相位只处理 APPEND_ONLY 历史；其它层与 trigger 不变。"""
        ...


# -- provider --------------------------------------------------------------


class ProviderProtocol(Protocol):
    """LLM 调用抽象；agent 循环只依赖该协议。"""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """发起一次非流式请求并返回完整响应。"""
        ...


class StreamingProviderProtocol(ProviderProtocol, Protocol):
    """可选 provider 能力：按增量产出台词，结束时携带完整响应。"""

    def stream(self, request: LLMRequest) -> AsyncIterator[LLMStreamChunk]:
        """产出一个请求的流式块；完整响应是提交与记录的唯一依据。"""
        ...


# -- store -----------------------------------------------------------------


class StoreProtocol(Protocol):
    """无语义的共享记录流：按顺序保存和读取 seq/kind/data，不解释种类与内容。

    这是横切持久化设施，不是 role 专属功能；因 role 是最内层消费者而 hosted 在
    role 合同里，conversation/pipeline 等上层可直接 import（上层→下层）。组合根
    创建唯一实例并注入各域，全局 seq 使一条流即可全量回放。各域拥有自己的编码
    门面（RoleStore、MeetingRecorder）只写自己的 kinds：写是窄口追加、立即提交、
    不跨域写；读是分层投影——组合根/审计读全量，域按 identity+kind 投影，角色
    只见自己的历史投影，永不接触原始流。
    """

    def append(self, kind: str, data: Any) -> Record:
        """追加一条记录并返回带序号的实际记录。"""
        ...

    def append_many(self, items: Sequence[tuple[str, Any]]) -> list[Record]:
        """原子追加一批记录，保持调用方给出的顺序。"""
        ...

    def read(
        self,
        *,
        after_seq: int = 0,
        limit: int | None = None,
        kind: str | None = None,
    ) -> list[Record]:
        """按序号升序读取记录，可按种类过滤。"""
        ...

    @property
    def latest_seq(self) -> int:
        """返回记录流末端序号；空流为 0。"""
        ...


class RoleStoreProtocol(Protocol):
    """角色仓储：加载/重放角色投影，并原子提交卡、配置与历史记录。"""

    def load(
        self,
        role_id: str,
        card: RoleCard,
        configs: dict[str, Any],
        *,
        ensure_open: bool = True,
    ) -> RoleState:
        """读取记录并重放为角色状态；首次打开时可写入初始快照。"""
        ...

    def save(
        self,
        role_id: str,
        *,
        card: RoleCard,
        configs: dict[str, Any],
        updates: tuple[RoleUpdate, ...],
        history: tuple[HistoryEntry, ...],
    ) -> tuple[HistoryEntry, ...]:
        """原子写入字段审计、历史追加与最新快照，返回已提交历史。"""
        ...

    def checkpoint_due(self, role_id: str) -> bool:
        """判断角色累计新增记录是否达到检查点间隔。"""
        ...

    def checkpoint_if_due(
        self,
        role_id: str,
        *,
        card: RoleCard,
        configs: dict[str, Any],
        history: tuple[HistoryEntry, ...],
        last_seq: int,
        force: bool = False,
    ) -> bool:
        """达到间隔或 force 时写派生侧车检查点；失败不影响权威提交。"""
        ...

    def records(self, role_id: str) -> list[Record]:
        """返回属于指定角色的权威记录。"""
        ...


# -- hooks -----------------------------------------------------------------


AfterContextBuild = Callable[
    [RoleHookContext, AssembledContext],
    AssembledContext | None | Awaitable[AssembledContext | None],
]
BeforeLLMRequest = Callable[
    [RoleHookContext, LLMRequestOptions],
    LLMRequestOptions | None | Awaitable[LLMRequestOptions | None],
]
AfterParse = Callable[
    [RoleHookContext, ModelResponse],
    ModelResponse | None | Awaitable[ModelResponse | None],
]
BeforeToolCall = Callable[
    [RoleHookContext, ToolCallContext], bool | Awaitable[bool]
]
AfterToolCall = Callable[
    [RoleHookContext, ToolExchange],
    ToolExchange | None | Awaitable[ToolExchange | None],
]
ToolLoopContinue = Callable[
    [RoleHookContext, ToolLoopState], bool | Awaitable[bool]
]


class RoleHooksPort(ABC):
    """角色钩子总线接口：注册相位与执行相位成对相邻。"""

    @abstractmethod
    def on_after_context_build(
        self, fn: AfterContextBuild
    ) -> Callable[[], None]:
        """注册上下文组装后的变换钩子。"""
        ...

    @abstractmethod
    async def after_context_build(
        self, context: RoleHookContext, build: AssembledContext
    ) -> AssembledContext:
        """上下文组装完成后的转换钩子。"""
        ...

    @abstractmethod
    def on_before_llm_request(
        self, fn: BeforeLLMRequest
    ) -> Callable[[], None]:
        """注册模型请求前的变换钩子。"""
        ...

    @abstractmethod
    async def before_llm_request(
        self, context: RoleHookContext, options: LLMRequestOptions
    ) -> LLMRequestOptions:
        """模型请求发出前的参数变换钩子。"""
        ...

    @abstractmethod
    def on_after_parse(self, fn: AfterParse) -> Callable[[], None]:
        """注册解析后的响应变换钩子。"""
        ...

    @abstractmethod
    async def after_parse(
        self, context: RoleHookContext, response: ModelResponse
    ) -> ModelResponse:
        """模型响应解析完成后的转换钩子。"""
        ...

    @abstractmethod
    def on_before_tool_call(
        self, fn: BeforeToolCall
    ) -> Callable[[], None]:
        """注册工具调用前的闸门钩子。"""
        ...

    @abstractmethod
    async def before_tool_call(
        self, context: RoleHookContext, call_context: ToolCallContext
    ) -> bool:
        """工具调用前的闸门；False 表示拒绝。"""
        ...

    @abstractmethod
    def on_after_tool_call(
        self, fn: AfterToolCall
    ) -> Callable[[], None]:
        """注册工具结果后的变换钩子。"""
        ...

    @abstractmethod
    async def after_tool_call(
        self, context: RoleHookContext, exchange: ToolExchange
    ) -> ToolExchange:
        """工具结果返回后的转换钩子。"""
        ...

    @abstractmethod
    def on_tool_loop_continue(
        self, fn: ToolLoopContinue
    ) -> Callable[[], None]:
        """注册工具循环继续决策钩子。"""
        ...

    @abstractmethod
    async def tool_loop_continue(
        self, context: RoleHookContext, state: ToolLoopState
    ) -> bool:
        """工具结果回填后是否继续请求模型；False 表示结束循环。"""
        ...


# -- else -------------------------------------------------------------------


__all__ = [
    "ResponseParser",
    "ResultRouter",
    "ToolGateway",
    "ContextContributor",
    "ContextProtocol",
    "ProviderProtocol",
    "StoreProtocol",
    "RoleStoreProtocol",
    "AfterContextBuild",
    "AfterParse",
    "AfterToolCall",
    "BeforeLLMRequest",
    "BeforeToolCall",
    "RoleHooksPort",
    "ToolLoopContinue",
]
