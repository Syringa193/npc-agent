"""面向游戏的外部会话门面，隐藏 Pipeline 装配与对话内部结构。

统一适配 EngineEvent、转发 Effect 与扩展信号、管理角色生命周期和查询；事件只
暴露订阅投影，适配器启停与游戏状态端口可选。本层不拥有对话语义或世界真相。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from conversation.plugins.api import PluginAPI
from conversation.role.hooks import RoleHookAPI
from conversation.role.protocols import ContextContributor, StoreProtocol
from conversation.role.types import (
    HistoryEntry,
    HistoryObservation,
    Record,
    RoleCard,
    RoleView,
)
from conversation.types import (
    Activation,
    ActivationStrategy,
    Effect,
    EffectReceipt,
    EventStreamView,
    RecoveryReport,
    TurnAbortOutcome,
    TurnResult,
)
from inbound.adapters import EngineEvent, InputAdapter
from interfaces import InterfaceAPI
from pipeline.adapter import AdapterLifecycle, GameStatePort
from pipeline.core import Pipeline
from pipeline.presets import PresetStack


class GameSession:
    """隐藏 Pipeline 装配细节，为游戏提供稳定的输入、输出与查询入口。

    只转发公开门面方法；events 是只读订阅投影，不能广播伪造提交事实。可选
    lifecycle/state_port 由游戏实现，框架不规定资源与存档格式。
    """

    def __init__(
        self,
        pipeline: Pipeline,
        *,
        input_adapter: InputAdapter | None = None,
        lifecycle: AdapterLifecycle | None = None,
        preset_stack: PresetStack | None = None,
        state_port: GameStatePort | None = None,
    ) -> None:
        """绑定已装配的管线、可选输入适配器、生命周期、预设与状态端口。"""
        self._pipeline = pipeline
        self._input_adapter = input_adapter
        self._lifecycle = lifecycle
        self._preset_stack = preset_stack
        self._state_port = state_port
        self._events = EventStreamView(pipeline.events)
        self._started = False
        self._closed = False

    @property
    def events(self) -> EventStreamView:
        """返回会话只读事件订阅投影。"""
        return self._events

    @property
    def recovery_report(self) -> RecoveryReport:
        """返回启动对账报告；未启动过对账时为空。"""
        return self._pipeline.recovery_report

    async def abort_turn(
        self,
        role_id: str,
        reason: str = "aborted",
        *,
        timeout: float | None = None,
    ) -> TurnAbortOutcome:
        """主动关闭目标节点的排队票与活跃 Turn；不主动丢弃 pending。"""
        return await self._pipeline.abort_turn(
            role_id, reason, timeout=timeout
        )

    def resolve_action(
        self,
        role_id: str,
        turn_id: str,
        action_id: str,
        *,
        ok: bool,
        reason: str = "resolved",
    ) -> bool:
        """标记启动对账发现的未落地动作已处理，返回事实是否落账。"""
        return self._pipeline.resolve_action(
            role_id, turn_id, action_id, ok=ok, reason=reason
        )

    def resolve_effect(
        self,
        idempotency_key: str,
        *,
        delivered: bool,
        reason: str = "resolved",
    ) -> bool:
        """标记启动对账发现的未落地 effect 已处理，不自动重放。"""
        return self._pipeline.resolve_effect(
            idempotency_key, delivered=delivered, reason=reason
        )

    def usage_snapshot(self) -> dict:
        """返回按回合、角色与会话的 token/缓存/成本合计。"""
        return self._pipeline.usage_snapshot()

    def trace_records(self, trace_id: str) -> list[Record]:
        """返回同一 trace 关联的记录事实。"""
        return self._pipeline.trace_records(trace_id)

    async def start(self) -> None:
        """启动可选游戏适配器；重复启动不重复调用生命周期。"""
        if self._closed:
            raise RuntimeError("GameSession 已停止，不能重新启动")
        if self._started:
            return
        if self._lifecycle is not None:
            await self._lifecycle.start()
        self._started = True

    async def stop(self) -> None:
        """按 wait_idle→runtime close→preset close→adapter stop 固定顺序清理。

        嵌套 finally 保证前一步失败仍执行后续资源释放；后发生的异常可能替换
        先发生的异常，但所有清理步骤都会尝试。停止只执行一次，之后会话不可
        重新启动。
        """
        if self._closed:
            return
        try:
            await self._pipeline.wait_idle()
        finally:
            try:
                await self._pipeline.close()
            finally:
                try:
                    if self._preset_stack is not None:
                        self._preset_stack.close()
                finally:
                    try:
                        if self._lifecycle is not None:
                            await self._lifecycle.stop()
                    finally:
                        self._started = False
                        self._closed = True

    # -- 插件装配 --------------------------------------------------------
    def make_api(self) -> PluginAPI:
        """创建表层插件 API。"""
        return self._pipeline.make_api()

    def make_role_hooks_api(self) -> RoleHookAPI:
        """创建角色钩子 API。"""
        return self._pipeline.make_role_hooks_api()

    def interface_api(self) -> InterfaceAPI:
        """创建接口层插件 API。"""
        return self._pipeline.interface_api()

    def register_context_source(
        self, contributor: ContextContributor
    ) -> Callable[[], None]:
        """注册开发者拥有的长期上下文来源，返回撤销函数。"""
        return self._pipeline.register_context_source(contributor)

    def register_history_renderer(
        self,
        event_kind: str,
        renderer: Callable[[HistoryObservation], HistoryEntry],
        *,
        modality: str = "*",
    ) -> None:
        """为角色历史注册一个事件/感官渲染器。"""
        self._pipeline.register_history_renderer(
            event_kind, renderer, modality=modality
        )

    def register_inbound_handler(
        self, event_type: type, handler: Callable
    ) -> Callable[[], None]:
        """注册自定义入站信号处理器。"""
        return self._pipeline.register_inbound_handler(event_type, handler)

    # -- 外部传话（event = 门面方法）-------------------------------------
    async def submit_engine_event(
        self, event: EngineEvent
    ) -> list[TurnResult | None]:
        """把一个引擎事件适配为角色感知后提交。"""
        return await self.submit_engine_batch([event])

    async def submit_engine_batch(
        self, events: Iterable[EngineEvent]
    ) -> list[TurnResult | None]:
        """先按输入顺序完成适配，再作为 Effect 批次提交。

        批次只保持提交顺序，不引入批次屏障或跨角色原子性；每个角色仍按自己的
        准入与调度机制独立执行。
        """
        if self._input_adapter is None:
            raise RuntimeError("GameSession 未配置 InputAdapter")
        effects = [
            effect
            for event in events
            for effect in self._input_adapter.adapt(event)
        ]
        return await self._pipeline.submit_batch(effects)

    async def submit(self, event: object) -> TurnResult | None:
        """提交已经构造好的外部信号；节点操作使用 Effect。"""
        return await self._pipeline.submit(event)

    async def submit_batch(self, events: list[object]) -> list[TurnResult | None]:
        """提交已经构造好的外部信号批次。"""
        return await self._pipeline.submit_batch(events)

    async def perceive_role(
        self,
        role_id: str,
        payload: dict | None = None,
        *,
        source_id: str | None = None,
        message_role: str = "system",
        activation: Activation = Activation.AUTO,
        preempt: bool = False,
        meta: dict | None = None,
        idempotency_key: str = "",
    ) -> TurnResult | None:
        """把开放感知载荷直接交给角色，默认经过廉价激活闸门。"""
        return await self._pipeline.perceive_role(
            role_id,
            payload,
            source_id=source_id,
            message_role=message_role,
            activation=activation,
            preempt=preempt,
            meta=meta,
            idempotency_key=idempotency_key,
        )

    def set_default_activation_strategy(
        self, strategy: ActivationStrategy | None
    ) -> ActivationStrategy | None:
        """设置未覆盖角色使用的默认激活策略，返回旧策略。"""
        return self._pipeline.set_default_activation_strategy(strategy)

    def set_role_activation_strategy(
        self, role_id: str, strategy: ActivationStrategy | None
    ) -> ActivationStrategy | None:
        """为单个角色绑定激活策略；None 清除覆盖并回退默认。"""
        return self._pipeline.set_role_activation_strategy(role_id, strategy)

    async def open_role(
        self,
        card: RoleCard,
        *,
        configs: dict | None = None,
    ) -> RoleView:
        """打开角色并返回只读视图；configs 是可选开放配置袋。"""
        return await self._pipeline.open_role(card, configs=configs)

    async def close_role(
        self,
        role_id: str,
        reason: str = "",
        *,
        drain: bool = True,
        drain_timeout: float | None = 30.0,
    ) -> None:
        """关闭角色并归档；默认先 drain 活跃 Turn。"""
        await self._pipeline.close_role(
            role_id,
            reason,
            drain=drain,
            drain_timeout=drain_timeout,
        )

    async def cancel_role(self, role_id: str, reason: str = "canceled") -> None:
        """取消角色当前工作。"""
        await self._pipeline.cancel_role(role_id, reason)

    async def deliver_effect(self, effect: Effect) -> EffectReceipt:
        """通过唯一效果入口改变节点状态。"""
        return await self._pipeline.deliver_effect(effect)

    def update_role_card(self, role_id: str, updates: dict) -> tuple[str, ...] | None:
        """通过目标节点的卡更新入口提交管理性更新。"""
        return self._pipeline.update_role_card(role_id, updates)

    async def update_edge(
        self,
        source_id: str,
        target_id: str,
        config: dict | None = None,
        reason: str = "",
    ) -> None:
        """增删纯通道边；config=None 表示删除。"""
        await self._pipeline.update_edge(source_id, target_id, config, reason)

    def enable_channel_permissions(
        self, permissions: dict[tuple[str, str], dict] | None = None
    ) -> None:
        """在已安装的通道路由上启用或替换整张权限表。"""
        self._pipeline.enable_channel_permissions(permissions)

    def direct_speech(self, turn_id: str, targets: Iterable[str]) -> None:
        """标记一个回合的定向受众。"""
        self._pipeline.direct_speech(turn_id, targets)

    def clear_direct_speech(self, turn_id: str) -> None:
        """清除一个回合的定向受众。"""
        self._pipeline.clear_direct_speech(turn_id)

    def set_channel_permission(
        self, source_id: str, target_id: str, data: dict | None
    ) -> None:
        """设置一条通道权限。"""
        self._pipeline.set_channel_permission(source_id, target_id, data)

    def remove_channel_permission(
        self, source_id: str, target_id: str
    ) -> None:
        """删除一条通道权限。"""
        self._pipeline.remove_channel_permission(source_id, target_id)

    async def wait_idle(self) -> None:
        """等待当前会话的对话工作结束。"""
        await self._pipeline.wait_idle()

    # -- 只读查询 --------------------------------------------------------
    def get_role_view(self, role_id: str) -> RoleView | None:
        """返回角色只读视图。"""
        return self._pipeline.get_role_view(role_id)

    def get_role_history(
        self, role_id: str, limit: int | None = None
    ) -> tuple[HistoryEntry, ...] | None:
        """返回角色中立历史。"""
        return self._pipeline.get_role_history(role_id, limit)

    def list_role_ids(self) -> tuple[str, ...]:
        """返回当前打开的角色 id。"""
        return self._pipeline.list_role_ids()

    @property
    def records(self) -> StoreProtocol:
        """返回会话记录存储，供宿主与插件读取。"""
        return self._pipeline.records

    def get_role_records(self, role_id: str) -> list[Record]:
        """读取角色权威记录流。"""
        return self._pipeline.get_role_records(role_id)

    def routing_snapshot(self) -> dict:
        """返回通道路由的只读快照。"""
        return self._pipeline.routing_snapshot()

    def snapshot(self) -> dict:
        """返回会话观测快照。"""
        return self._pipeline.snapshot()

    # -- 游戏状态导入导出 ------------------------------------------------
    def export_game_state(self) -> dict:
        """导出游戏侧状态；未配置状态端口时明确报错。"""
        if self._state_port is None:
            raise RuntimeError("GameSession 未配置 GameStatePort")
        return self._state_port.export_state()

    def import_game_state(self, state: dict) -> None:
        """恢复游戏侧状态；未配置状态端口时明确报错。"""
        if self._state_port is None:
            raise RuntimeError("GameSession 未配置 GameStatePort")
        self._state_port.import_state(state)