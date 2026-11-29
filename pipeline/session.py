"""面向游戏的外部会话门面，隐藏 Pipeline 装配与对话内部结构。

统一适配 EngineEvent、转发中性信号、管理角色生命周期和查询；事件只暴露订阅
投影，适配器启停与游戏状态端口可选。本层不拥有对话语义或世界真相。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from inbound.adapters import EngineEvent, InputAdapter
from pipeline.core import Pipeline
from pipeline.adapter import AdapterLifecycle, GameStatePort
from pipeline.presets import PresetStack
from conversation.event_stream import EventStreamView
from conversation.plugins.api import PluginAPI
from conversation.role.hooks import RoleHookAPI
from conversation.role.types import HistoryEntry, Record, RecordStore, RoleCard, RoleView
from conversation.types import (
    Activation,
    Effect,
    EffectReceipt,
    PerceivedEvent,
    StateUpdate,
    TurnResult,
)
from interfaces import InterfaceAPI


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

    @property
    def events(self) -> EventStreamView:
        """返回会话只读事件订阅投影。"""
        return self._events

    async def start(self) -> None:
        """启动可选游戏适配器。"""
        if self._lifecycle is not None:
            await self._lifecycle.start()

    async def stop(self) -> None:
        """按 wait_idle→runtime close→preset close→adapter stop 固定顺序清理。

        嵌套 finally 保证前一步失败仍执行后续资源释放；后发生的异常可能替换
        先发生的异常，但所有清理步骤都会尝试，调用方不会误以为资源已释放。
        """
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
                    if self._lifecycle is not None:
                        await self._lifecycle.stop()

    def make_api(self) -> PluginAPI:
        """创建表层插件 API。"""
        return self._pipeline.make_api()

    def make_role_hooks_api(self) -> RoleHookAPI:
        """创建角色钩子 API。"""
        return self._pipeline.make_role_hooks_api()

    def interface_api(self) -> InterfaceAPI:
        """创建接口层插件 API。"""
        return self._pipeline.interface_api()

    def register_inbound_handler(
        self, event_type: type, handler: Callable
    ) -> Callable[[], None]:
        """注册自定义入站信号处理器。"""
        return self._pipeline.register_inbound_handler(event_type, handler)

    async def submit_engine_event(
        self, event: EngineEvent
    ) -> list[TurnResult | None]:
        """把一个引擎事件适配为角色感知后提交。"""
        return await self.submit_engine_batch([event])

    async def submit_engine_batch(
        self, events: Iterable[EngineEvent]
    ) -> list[TurnResult | None]:
        """先按输入顺序完成适配，再作为中性信号批次提交。

        批次只保持提交顺序，不引入批次屏障或跨角色原子性；每个角色仍按自己的
        准入与调度机制独立执行。
        """
        if self._input_adapter is None:
            raise RuntimeError("GameSession 未配置 InputAdapter")
        perceived = [
            signal
            for event in events
            for signal in self._input_adapter.adapt(event)
        ]
        return await self._pipeline.submit_batch(perceived)

    async def submit(
        self, event: PerceivedEvent | StateUpdate
    ) -> TurnResult | None:
        """提交已经构造好的中性信号。"""
        return await self._pipeline.submit(event)

    async def submit_batch(
        self, events: list[PerceivedEvent | StateUpdate]
    ) -> list[TurnResult | None]:
        """提交已经构造好的中性信号批次。"""
        return await self._pipeline.submit_batch(events)

    async def perceive_role(
        self,
        role_id: str,
        payload: dict | None = None,
        *,
        source_id: str | None = None,
        message_role: str = "system",
        activation: Activation = Activation.AUTO,
        meta: dict | None = None,
    ) -> TurnResult | None:
        """把开放感知载荷直接交给角色，默认经过廉价激活闸门。"""
        return await self._pipeline.perceive_role(
            role_id,
            payload,
            source_id=source_id,
            message_role=message_role,
            activation=activation,
            meta=meta,
        )

    async def open_role(self, card: RoleCard) -> RoleView:
        """打开角色并返回只读视图。"""
        return await self._pipeline.open_role(card)

    async def close_role(self, role_id: str, reason: str = "") -> None:
        """关闭角色并归档。"""
        await self._pipeline.close_role(role_id, reason)

    async def cancel_role(self, role_id: str, reason: str = "canceled") -> None:
        """取消角色当前工作。"""
        await self._pipeline.cancel_role(role_id, reason)

    async def deliver_effect(self, effect: Effect) -> EffectReceipt:
        """通过唯一效果入口改变节点状态。"""
        return await self._pipeline.deliver_effect(effect)

    async def update_edge(
        self,
        source_id: str,
        target_id: str,
        config: dict | None = None,
        reason: str = "",
    ) -> None:
        """增删纯通道边；config=None 表示删除。"""
        await self._pipeline.update_edge(source_id, target_id, config, reason)

    async def wait_idle(self) -> None:
        """等待当前会话的对话工作结束。"""
        await self._pipeline.wait_idle()

    def update_role_card(self, role_id: str, updates: dict) -> tuple[str, ...] | None:
        """通过角色域统一提交卡更新。"""
        return self._pipeline.update_role_card(role_id, updates)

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
    def records(self) -> RecordStore:
        """返回会话记录存储，供宿主与插件读取。"""
        return self._pipeline.records

    def get_role_records(self, role_id: str) -> list[Record]:
        """读取角色权威记录流。"""
        return self._pipeline.get_role_records(role_id)

    def snapshot(self) -> dict:
        """返回会话观测快照。"""
        return self._pipeline.snapshot()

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
