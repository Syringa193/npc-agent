"""角色层共享接口：只描述能力表面，不依赖具体实现。

跨 context、agent、hooks、provider、store 的 Protocol 集中放在这里，避免循环
import 与把执行文件变成合同目录。无行为数据放 role/types.py；子域专有的
DTO 与执行机器仍由所属文件持有。TYPE_CHECKING 只用于避免合同之间的运行期环。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Sequence
from typing import TYPE_CHECKING, Any, Protocol

from conversation.role.types import (
    ContextBuild,
    ContextPolicy,
    HistoryEntry,
    LLMRequest,
    LLMResponse,
    Message,
    ModelResponse,
    ResultRouteContext,
    RoleCard,
    RoleHookContext,
    RoleRecord,
    StabilityTier,
    ToolCall,
    ToolCallContext,
    ToolExchange,
    ToolLoopState,
    ToolPolicy,
    ToolResult,
    TurnPhase,
    TurnProduct,
    TurnToken,
)

if TYPE_CHECKING:
    from conversation.role.context.compaction.types import (
        CompactionRequest,
        CompactionResult,
    )

AfterContextBuild = Callable[
    [RoleHookContext, ContextBuild],
    ContextBuild | None | Awaitable[ContextBuild | None],
]
BeforeLLMRequest = Callable[
    [RoleHookContext, LLMRequest],
    LLMRequest | None | Awaitable[LLMRequest | None],
]
BeforeParse = Callable[
    [RoleHookContext, str], str | None | Awaitable[str | None]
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


class ContextPipeline(Protocol):
    """可替换上下文管线：来源注册、构建与显式压缩。"""

    def register(self, contributor: ContextContributor) -> Callable[[], None]:
        """注册一个上下文来源，返回撤销函数。"""
        ...

    def build(
        self,
        role: ContextRolePort,
        intent_kind: str,
        trigger: dict,
        game_view: dict | None,
    ) -> ContextBuild:
        """构建当前回合的上下文；必须保留 trigger。"""
        ...

    async def compact(
        self,
        build: ContextBuild,
        *,
        role_id: str,
        turn_id: str,
        history_count: int,
        max_prompt_chars: int | None,
        options: dict,
    ) -> ContextBuild:
        """在显式压缩相位处理上下文；必须保留 trigger 与预算。"""
        ...


class Compactor(Protocol):
    """可替换压缩策略；只接收已构建上下文，不保证包含被来源裁剪的历史。"""

    def __call__(
        self, request: CompactionRequest
    ) -> CompactionResult | Awaitable[CompactionResult]:
        """压缩一次上下文构建；实现可同步或异步。"""
        ...


class SchemaSource(Protocol):
    """动作或效果注册表暴露的 JSON schema 来源。"""

    def schemas(self) -> dict[str, dict[str, Any]]:
        """返回全部已注册项的 JSON schema。"""
        ...


class EventSink(Protocol):
    """角色回合向外发布只读观测事实的最小出口。"""

    async def emit(self, event: object) -> None:
        """广播一条已发生的事实。"""
        ...


class ContextRolePort(Protocol):
    """上下文组装需要的只读角色表面。"""

    @property
    def id(self) -> str:
        """角色唯一标识。"""
        ...

    @property
    def card(self) -> RoleCard:
        """当前角色卡只读视图。"""
        ...

    @property
    def context_policy(self) -> ContextPolicy:
        """按当前角色卡派生的上下文策略。"""
        ...

    @property
    def tool_policy(self) -> ToolPolicy:
        """按当前角色卡派生的工具策略。"""
        ...

    def history_snapshot(self, limit: int | None = None) -> tuple[HistoryEntry, ...]:
        """返回独立历史快照；上下文与记忆只通过快照读取。"""
        ...

    def response_schema(self) -> dict:
        """返回当前角色模型输出协议 schema。"""
        ...


class ContextContributor(Protocol):
    """按稳定性层级渲染消息的上下文来源。"""

    source: str
    tier: StabilityTier

    def render(
        self,
        role: ContextRolePort,
        intent_kind: str,
        trigger: dict,
        game_view: dict | None,
    ) -> list[Message]:
        """返回本来源生成的消息；无内容时返回空列表。"""
        ...


class MemoryStrategy(Protocol):
    """可替换记忆能力：向上下文提供一个 role-aware contributor。"""

    def contributor(self) -> ContextContributor:
        """返回记忆能力的上下文来源。"""
        ...


class GameViewProvider(Protocol):
    """按角色读取游戏侧视图；没有视图时返回 None。"""

    def __call__(self, role_id: str) -> dict[str, Any] | None:
        """返回该角色已知的游戏视图。"""
        ...


class AgentRolePort(Protocol):
    """agent loop 只需要角色卡身份与降级台词。"""

    @property
    def card(self) -> RoleCard:
        """角色卡的只读表面。"""
        ...


class ResponseParse(Protocol):
    """模型格式合同：同时拥有输出 schema 与原始响应解析。"""

    def schema(
        self,
        actions: dict[str, dict],
        effects: dict[str, dict],
        tools: list[dict],
    ) -> dict:
        """返回与 parse 一致的模型输出 JSON schema。"""
        ...

    def parse(
        self, raw: str, native_calls: tuple[ToolCall, ...] = ()
    ) -> ModelResponse:
        """把原始文本与原生工具调用解析为模型中间响应。"""
        ...


class ResultRouter(Protocol):
    """Role 层结果路由：决定本地修改与交给 Runtime 的命令。"""

    def route(
        self, context: ResultRouteContext, response: ModelResponse
    ) -> TurnProduct | Awaitable[TurnProduct]:
        """返回 RolePatch 与 RuntimeCommands 组成的完整回合产物。"""
        ...


class RoleHooksRegistry(Protocol):
    """角色钩子的注册表面；默认实现由 RoleHooks 提供。"""

    def on_after_context_build(
        self, fn: AfterContextBuild
    ) -> Callable[[], None]:
        """注册上下文组装后的变换钩子。"""
        ...

    def on_before_llm_request(
        self, fn: BeforeLLMRequest
    ) -> Callable[[], None]:
        """注册模型请求前的变换钩子。"""
        ...

    def on_before_parse(self, fn: BeforeParse) -> Callable[[], None]:
        """注册解析前的文本清洗钩子。"""
        ...

    def on_after_parse(self, fn: AfterParse) -> Callable[[], None]:
        """注册解析后的响应变换钩子。"""
        ...

    def register_response_parse(
        self, parser: ResponseParse
    ) -> Callable[[], None]:
        """注册模型格式解析器覆盖。"""
        ...

    def register_result_router(
        self, router: ResultRouter
    ) -> Callable[[], None]:
        """注册结果路由器覆盖。"""
        ...

    def on_before_tool_call(
        self, fn: BeforeToolCall
    ) -> Callable[[], None]:
        """注册工具调用前的闸门钩子。"""
        ...

    def on_after_tool_call(
        self, fn: AfterToolCall
    ) -> Callable[[], None]:
        """注册工具结果后的变换钩子。"""
        ...

    def on_tool_loop_continue(
        self, fn: ToolLoopContinue
    ) -> Callable[[], None]:
        """注册工具循环继续决策钩子。"""
        ...


class RoleHooksPort(Protocol):
    """agent loop 需要的最小角色钩子表面。"""

    async def after_context_build(
        self, context: RoleHookContext, build: ContextBuild
    ) -> ContextBuild:
        """上下文组装完成后的转换钩子。"""
        ...

    async def before_llm_request(
        self, context: RoleHookContext, request: LLMRequest
    ) -> LLMRequest:
        """模型请求发出前的转换钩子。"""
        ...

    async def before_parse(self, context: RoleHookContext, raw: str) -> str:
        """原始输出解析前的清洗钩子。"""
        ...

    async def after_parse(
        self, context: RoleHookContext, response: ModelResponse
    ) -> ModelResponse:
        """模型响应解析完成后的转换钩子。"""
        ...

    def response_parse(self, default: ResponseParse) -> ResponseParse:
        """返回本角色覆盖的模型格式解析器，否则使用注入默认实现。"""
        ...

    def result_router(self, default: ResultRouter) -> ResultRouter:
        """返回本角色覆盖的结果路由器，否则使用注入默认实现。"""
        ...

    async def before_tool_call(
        self, context: RoleHookContext, call_context: ToolCallContext
    ) -> bool:
        """工具调用前的闸门；False 表示拒绝。"""
        ...

    async def after_tool_call(
        self, context: RoleHookContext, exchange: ToolExchange
    ) -> ToolExchange:
        """工具结果返回后的转换钩子。"""
        ...

    async def tool_loop_continue(
        self, context: RoleHookContext, state: ToolLoopState
    ) -> bool:
        """工具结果回填后是否继续请求模型；False 表示结束循环。"""
        ...


class RoleHooksStack(RoleHooksRegistry, RoleHooksPort, Protocol):
    """可作为 parent 传递的完整角色钩子栈。"""


class AgentTurnHost(Protocol):
    """RoleAgent 执行一个回合所需的最小角色运行时能力。"""

    @property
    def phase(self) -> TurnPhase:
        """当前回合的观测相位。"""
        ...

    @property
    def current_token(self) -> TurnToken | None:
        """活跃回合身份；没有活跃回合时为 None。"""
        ...

    def advance_phase(self, phase: TurnPhase) -> None:
        """上报本回合的观测相位。"""
        ...

    def raise_if_aborted(self) -> None:
        """若回合已中止则抛出协作中止异常。"""
        ...

    def raise_if_token_invalid(self, token: TurnToken) -> None:
        """若令牌已被新激活取代则抛出失效异常。"""
        ...


class ToolGateway(Protocol):
    """角色只读工具执行网关；由组合根注入具体实现。"""

    async def execute(self, call: ToolCall, role_id: str) -> ToolResult | None:
        """执行一次只读工具调用；没有观察信息时允许返回 None。"""
        ...


class ToolSchemaProvider(Protocol):
    """工具 schema 来源；与工具执行网关可以分开实现。"""

    def schemas(self, names: Iterable[str] | None = None) -> list[dict[str, Any]]:
        """返回工具 schema，可按角色白名单过滤。"""
        ...


class LLMProvider(Protocol):
    """LLM 调用抽象；agent 循环只依赖该协议。"""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """发起一次非流式请求并返回完整响应。"""
        ...


class RoleStore(Protocol):
    """角色历史存档协议；角色卡与运行状态不属于 store。

    load/save 只交换带版本与 seq 的历史记录；save 必须原子覆盖并在失败时保留
    旧快照，不得修改调用方输入。游戏侧负责卡字段的持久化。
    """

    def load(self, role_id: str) -> RoleRecord:
        """读取角色历史；不存在时返回空记录。"""
        ...

    def save(self, role_id: str, history: Sequence[HistoryEntry]) -> None:
        """原子覆盖历史快照；失败时保持旧快照，且不得修改或保留输入。"""
        ...

    def delete(self, role_id: str) -> bool:
        """删除存档；返回是否存在并已删除。"""
        ...

    def list_ids(self) -> tuple[str, ...]:
        """列出所有可读取的角色 id。"""
        ...


__all__ = [
    "AfterContextBuild",
    "AfterParse",
    "AfterToolCall",
    "AgentRolePort",
    "AgentTurnHost",
    "BeforeLLMRequest",
    "BeforeParse",
    "BeforeToolCall",
    "Compactor",
    "ContextContributor",
    "ContextPipeline",
    "ContextRolePort",
    "EventSink",
    "GameViewProvider",
    "LLMProvider",
    "MemoryStrategy",
    "ResponseParse",
    "ResultRouter",
    "RoleHooksPort",
    "RoleHooksRegistry",
    "RoleHooksStack",
    "RoleStore",
    "SchemaSource",
    "ToolGateway",
    "ToolLoopContinue",
    "ToolSchemaProvider",
]
