"""单角色主对象：card、开放 configs、历史投影与字段级修改入口。

Role 只拥有自己的直属属性与写入不变量；状态事务、快照与历史投影的实现放在
services.py，接口形状来自 protocols.py。card 与 history 固定，configs 是可选、
数量可变的开放配置袋。感知到达即记录并持久化，是否开工由 RoleRuntime 决定；
台词在持久化提交点写入历史。每条历史带全局记录 seq，供 Turn 记录 knowledge_upto。
"""

from __future__ import annotations

import copy
from typing import Any

from .agent.role_agent import RoleAgent
from .history import HistoryRenderers
from .protocols import (
    AgentTurnHost,
    ContextProtocol,
    EventSink,
    HistoryRendererPort,
    ProviderProtocol,
    ResponseParser,
    ResultRouter,
    RoleHooksPort,
    RoleStoreProtocol,
    SayDeltaPort,
    StoreProtocol,
    ToolGateway,
)
from .types import (
    AgentTurnOutcome,
    ContextPolicy,
    HistoryEntry,
    HistoryObservation,
    RoleCard,
    RolePatch,
    RoleView,
    RoleWritePolicy,
    RoleWriter,
    ToolPolicy,
    TurnToken,
    is_assistant_speech,
)
from . import services


class Role:
    """角色状态与不变量的唯一所有者。

    Role 直接持有 card、history 与开放的 configs 配置袋；运行依赖交给内部
    RoleAgent，自身只保留 records、role_store、tool_gateway 与 response_parser
    等提交和 schema 所需的引用。所有修改都是字段级 RoleUpdate，经同一个
    apply_patch 事务提交；角色回合通过 RoleAgent 执行。
    """

    def __init__(
        self,
        card: RoleCard,
        history: list[HistoryEntry] | None = None,
        *,
        configs: dict[str, Any] | None = None,
        context: ContextProtocol,
        provider: ProviderProtocol,
        records: StoreProtocol,
        role_store: RoleStoreProtocol,
        hooks: RoleHooksPort,
        events: EventSink,
        response_parser: ResponseParser,
        result_router: ResultRouter,
        tool_gateway: ToolGateway | None = None,
        history_renderer: HistoryRendererPort | None = None,
        llm_timeout_seconds: float | None = 20.0,
        write_policy: RoleWritePolicy | None = None,
        last_seq: int | None = None,
    ) -> None:
        """用角色卡、开放配置与运行期依赖组装角色。"""
        self._card = card
        self._history: list[HistoryEntry] = list(history or [])
        self._seq = max(
            last_seq if last_seq is not None else 0,
            max((max(0, entry.seq) for entry in self._history), default=0),
        )
        self._configs = copy.deepcopy(dict(configs or {}))
        self._records = records
        self._role_store = role_store
        self._tool_gateway = tool_gateway
        self._response_parser = response_parser
        self._write_policy = write_policy or RoleWritePolicy()
        self._history_renderer = history_renderer or HistoryRenderers()
        self._agent = RoleAgent(
            context_builder=context,
            llm_provider=provider,
            role_hooks=hooks,
            events=events,
            records=records,
            tool_gateway=tool_gateway,
            llm_timeout_seconds=llm_timeout_seconds,
            write_policy=self._write_policy,
            response_parser=response_parser,
            result_router=result_router,
        )
        self._applying = False
        self._local_seq = 0
        services.validate_configs(self)

    @property
    def id(self) -> str:
        """角色唯一标识。"""
        return self._card.id

    @property
    def card(self) -> RoleCard:
        """当前角色卡的独立副本；调用方不能借嵌套字典修改活状态。"""
        return copy.deepcopy(self._card)

    @property
    def configs(self) -> dict[str, Any]:
        """开放配置袋的独立副本；未知键原样保留。"""
        return copy.deepcopy(self._configs)

    @property
    def context_policy(self) -> ContextPolicy:
        """从 configs['context'] 实时派生的上下文策略。"""
        return ContextPolicy.from_dict(self._configs.get("context", {}))

    @property
    def tool_policy(self) -> ToolPolicy:
        """从 configs['tool'] 实时派生的工具策略。"""
        return ToolPolicy.from_dict(self._configs.get("tool", {}))

    @property
    def speech_count(self) -> int:
        """已提交的自己发言条目数；观察与旁听条目不计入。"""
        return sum(
            1 for entry in self._history if is_assistant_speech(entry)
        )

    @property
    def last_seq(self) -> int:
        """历史高水位；包含已删除记录，Turn 用它记录本回合看到哪一步。"""
        return self._seq

    def tool_schemas(self) -> list[dict]:
        """返回当前工具策略允许声明给模型的工具 schema。"""
        policy = self.tool_policy
        if self._tool_gateway is None or policy.max_rounds <= 0:
            return []
        return self._tool_gateway.schemas(policy.allowed) or []

    def response_schema(self) -> dict:
        """按当前 parser 与可用工具组装输出协议。"""
        return self._response_parser.schema(self.tool_schemas())

    async def run_turn(
        self,
        trigger: dict,
        token: TurnToken,
        role_runtime: AgentTurnHost,
        message_role: str = "system",
        *,
        history_exclude_seq: int = 0,
        say_stream: SayDeltaPort | None = None,
    ) -> AgentTurnOutcome:
        """准备并执行一个角色回合，返回尚未提交的 AgentTurnOutcome。

        这里只协调上下文、模型与工具循环，不写历史、不发 effect、不交付输出；
        提交与交付由外层 Turn 控制。history_exclude_seq 是触发观察的记录序号，
        本轮上下文会跳过它，改由尾部 trigger 呈现一次；say_stream 只接收增量
        台词投影，不改变提交事实。
        """
        return await self._agent.run(
            self,
            trigger,
            token,
            role_runtime,
            message_role,
            history_exclude_seq=history_exclude_seq,
            say_stream=say_stream,
        )

    def render_history(
        self, observation: HistoryObservation | HistoryEntry
    ) -> HistoryEntry:
        """把感知事件渲染成角色视角条目；已渲染条目直接返回副本。"""
        if isinstance(observation, HistoryEntry):
            return copy.deepcopy(observation)
        return self._history_renderer.render(observation)

    def apply_patch(
        self, patch: RolePatch, *, writer: RoleWriter = RoleWriter.HOST
    ) -> RolePatch:
        """按写入来源校验边界后，原子应用字段更新与历史追加。

        `card` 支持 RoleCard 或直接字段映射；configs 按键合并，已知 context/tool
        配置在提交前校验；`history` 只做追加。所有记录在同一 RoleStore 事务内
        提交，失败回滚全部状态。越界写入整体拒绝，不做部分应用。
        """
        return services.apply_patch(self, patch, writer=writer)

    def history_snapshot(
        self, limit: int | None = None
    ) -> tuple[HistoryEntry, ...]:
        """返回与活角色独立的历史快照，并支持 limit。"""
        return services.history_snapshot(self, limit)

    def view(self) -> RoleView:
        """返回跨层只读快照；直属字段与历史水位直接暴露。"""
        return RoleView(
            card=self.card,
            configs=self.configs,
            speech_count=self.speech_count,
            last_seq=self.last_seq,
        )

    def restore_history(
        self,
        entries: tuple[HistoryEntry, ...] | list[HistoryEntry],
        *,
        last_seq: int | None = None,
    ) -> tuple[HistoryEntry, ...]:
        """按 RoleStore 重放结果重建历史投影；只允许抬高水位，不写 Store。"""
        return services.restore_history(self, entries, last_seq=last_seq)
