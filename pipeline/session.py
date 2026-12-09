"""面向游戏的外部会话门面，隐藏 Pipeline 装配与对话内部结构。

统一适配 EngineEvent、转发 Effect 与扩展信号、管理角色生命周期和查询；事件只
暴露订阅投影，适配器启停与游戏状态端口可选。本层不拥有对话语义或世界真相。
"""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from conversation.actions import Say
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
from conversation.turn_events import RolePatchCommitted, RoleUpdateRejected
from inbound.adapters import EngineEvent, InputAdapter
from interfaces import InterfaceAPI
from pipeline.adapter import AdapterLifecycle, GameStatePort
from pipeline.core import Pipeline
from pipeline.presets import PresetStack

_WORLD_HISTORY = {
    "event_kind": "world_event",
    "modality": "system",
    "relation": "observer",
    "identified": True,
    "source_kind": "game",
    "trust": "game",
}

_MESSAGE_HISTORY = {
    "event_kind": "message",
    "modality": "auditory",
    "relation": "direct",
    "identified": True,
    "source_kind": "game",
    "trust": "untrusted",
}

_SPEECH_HISTORY = {
    "event_kind": "speech",
    "modality": "auditory",
    "source_kind": "role",
    "trust": "untrusted",
}


@dataclass(frozen=True)
class RoleChange:
    """一次角色字段变更；accepted=False 时 value 为空、reason 说明拒绝原因。"""

    field: str
    value: Any
    accepted: bool
    reason: str = ""


@dataclass(frozen=True)
class InteractionResult:
    """一次高层对话动词的结果：目标角色、送达状态、原因与可选回合。

    changes 汇总本次调用关联回合实际提交与写入边界拒绝的角色字段变更；
    没有回合、history 追加或被过滤的越界更新不会作为字段变更返回。
    """

    role_id: str
    delivered: bool
    reason: str = ""
    turn: TurnResult | None = None
    changes: tuple[RoleChange, ...] = ()

    @property
    def replied(self) -> bool:
        """目标是否完成了一次实际执行台词的回合。"""
        return self.turn is not None and self.turn.spoke

    @property
    def say(self) -> str:
        """目标回合实际执行的台词拼接；没有回合或未执行台词时为空串。"""
        if self.turn is None:
            return ""
        return "\n".join(
            action.text
            for action in self.turn.executed
            if isinstance(action, Say) and action.text
        )


class _ChangeRecorder:
    """收集一次高层调用期间的角色字段提交与被拒事实。

    订阅是全局事件流；最终按 role_id + turn_id 过滤，因此同一进程并发调用
    不会把别的回合变更混进本次结果。history 追加不当作字段变更返回。
    """

    def __init__(self) -> None:
        """初始化空账本。"""
        self._entries: list[tuple[str, str, RoleChange]] = []
        self._unsubscribers: list[Callable[[], None]] = []

    def attach(self, events: EventStreamView) -> None:
        """订阅角色补丁提交与写入拒绝事件；调用方必须在 finally 中关闭。"""
        self._unsubscribers.append(
            events.on_event(RolePatchCommitted, self._on_committed)
        )
        self._unsubscribers.append(
            events.on_event(RoleUpdateRejected, self._on_rejected)
        )

    def _on_committed(self, event: RolePatchCommitted) -> None:
        """记录一个已提交补丁中的非历史字段。"""
        for update in event.patch.updates:
            if update.field == "history":
                continue
            self._entries.append(
                (
                    event.role_id,
                    event.turn_id,
                    RoleChange(
                        update.field,
                        copy.deepcopy(update.value),
                        True,
                    ),
                )
            )

    def _on_rejected(self, event: RoleUpdateRejected) -> None:
        """记录被写入边界拒绝的字段与原因。"""
        for field in event.fields:
            self._entries.append(
                (
                    event.role_id,
                    event.turn_id,
                    RoleChange(field, None, False, event.reason),
                )
            )

    def changes_for(
        self, role_id: str, turn_id: str
    ) -> tuple[RoleChange, ...]:
        """返回指定角色与回合的变更摘要；没有回合时为空。"""
        if not turn_id:
            return ()
        return tuple(
            change
            for owner, owner_turn, change in self._entries
            if owner == role_id and owner_turn == turn_id
        )

    def close(self) -> None:
        """撤销本次调用的全部订阅。"""
        for unsubscribe in reversed(self._unsubscribers):
            unsubscribe()
        self._unsubscribers.clear()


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

    # -- 高层对话动词 ----------------------------------------------------
    async def receive(
        self,
        role_id: str,
        payload: dict | None = None,
        *,
        source_id: str | None = None,
        activation: Activation = Activation.AUTO,
        interrupt: bool = False,
        message_role: str = "system",
        audience: str | Iterable[str] | None = None,
        whisper: bool = False,
        max_depth: int | None = None,
        speech_activation: Activation = Activation.AUTO,
        history: dict | None = None,
        meta: dict | None = None,
        idempotency_key: str = "",
        wait: bool = True,
    ) -> InteractionResult:
        """把开放输入交给角色，返回开发者级结果。

        activation 决定是否开工（NEVER 只记录、AUTO 由角色策略裁决、FORCE
        必须开工）；interrupt 仅与 FORCE 搭配，表示当前回合在提交点前可被
        中止。audience 约束本次回合发言的受众，whisper=True 时对受众匿名；
        max_depth 限制本回合发言的传播层数，speech_activation 决定听众是
        只听、可回还是必须回；history 覆盖历史渲染标签，meta 透传调度等
        开放工作元数据。
        """
        self._require_id(role_id)
        if payload is not None and not isinstance(payload, dict):
            raise TypeError("payload 必须是对象或 None")
        if interrupt and activation is not Activation.FORCE:
            raise ValueError("interrupt 仅允许与 Activation.FORCE 搭配")
        merged = self._history_meta(history, meta)
        self._attach_audience(merged, audience, whisper)
        self._apply_speech_controls(
            merged, max_depth, speech_activation
        )
        effect = Effect(
            source_id=source_id or "",
            target_id=role_id,
            kind="perceive",
            data=dict(payload or {}),
            message_role=message_role,
            activation=activation,
            preempt=interrupt,
            meta=merged,
            idempotency_key=idempotency_key,
        )
        recorder = _ChangeRecorder()
        recorder.attach(self._events)
        try:
            receipt = await self._pipeline.submit_effect(effect, wait=wait)
        finally:
            recorder.close()
        return self._result(role_id, receipt, recorder)

    async def announce(
        self,
        text: str,
        *,
        roles: str | Iterable[str] | None = None,
        source_id: str = "world",
        activation: Activation = Activation.NEVER,
        interrupt: bool = False,
        message_role: str = "system",
        wait: bool = True,
        history: dict | None = None,
        meta: dict | None = None,
        idempotency_key: str = "",
        audience: str | Iterable[str] | None = None,
        whisper: bool = False,
        max_depth: int | None = None,
        speech_activation: Activation = Activation.AUTO,
    ) -> tuple[InteractionResult, ...]:
        """向一组角色广播一条开放消息，返回逐角色结果。

        roles=None 表示当前全部在场角色；默认只记录世界事件，需要反应时
        显式提升 activation。audience/whisper 约束每个收件人回应时的下一层
        听众与身份呈现；interrupt 仅与 FORCE 搭配，逐个目标尝试抢占当前
        回合。提供幂等键时按收件人展开，避免全局账本只放行第一个收件人。
        """
        self._require_text(text)
        if interrupt and activation is not Activation.FORCE:
            raise ValueError("interrupt 仅允许与 Activation.FORCE 搭配")
        if whisper and audience is None:
            raise ValueError("whisper 需要同时指定 audience")
        audience = self._normalize_audience(audience)
        resolved = self._resolve_roles(roles)
        if not text:
            return tuple(
                InteractionResult(role_id, False, "empty_text")
                for role_id in resolved
            )
        merged = dict(_WORLD_HISTORY)
        merged.update(history or {})
        merged.update(meta or {})
        results = await asyncio.gather(
            *(
                self.receive(
                    role_id,
                    {"text": text},
                    source_id=source_id,
                    activation=activation,
                    interrupt=interrupt,
                    message_role=message_role,
                    audience=audience,
                    whisper=whisper,
                    history=merged,
                    wait=wait,
                    idempotency_key=(
                        f"{idempotency_key}:{role_id}"
                        if idempotency_key
                        else ""
                    ),
                    max_depth=max_depth,
                    speech_activation=speech_activation,
                )
                for role_id in resolved
            )
        )
        return tuple(results)

    async def tell(
        self,
        role_id: str,
        text: str,
        *,
        source_id: str = "game",
        message_role: str = "system",
        history: dict | None = None,
        meta: dict | None = None,
        idempotency_key: str = "",
    ) -> InteractionResult:
        """让角色知道一个事实：只记录观察，不请求开工。"""
        self._require_id(role_id)
        self._require_text(text)
        if not text:
            return InteractionResult(role_id, False, "empty_text")
        merged = dict(_WORLD_HISTORY)
        merged.update(history or {})
        merged.update(meta or {})
        return await self.receive(
            role_id,
            {"text": text},
            source_id=source_id,
            activation=Activation.NEVER,
            message_role=message_role,
            history=merged,
            idempotency_key=idempotency_key,
        )

    async def notify(
        self,
        role_id: str,
        text: str,
        *,
        source_id: str = "game",
        message_role: str = "system",
        audience: str | Iterable[str] | None = None,
        whisper: bool = False,
        max_depth: int | None = None,
        speech_activation: Activation = Activation.AUTO,
        history: dict | None = None,
        meta: dict | None = None,
        idempotency_key: str = "",
        wait: bool = True,
    ) -> InteractionResult:
        """让角色听到一条消息，由角色策略决定是否开工。"""
        self._require_id(role_id)
        self._require_text(text)
        if not text:
            return InteractionResult(role_id, False, "empty_text")
        merged = dict(_MESSAGE_HISTORY)
        merged.update(history or {})
        merged.update(meta or {})
        return await self.receive(
            role_id,
            {"text": text},
            source_id=source_id,
            activation=Activation.AUTO,
            message_role=message_role,
            audience=audience,
            whisper=whisper,
            max_depth=max_depth,
            speech_activation=speech_activation,
            history=merged,
            idempotency_key=idempotency_key,
            wait=wait,
        )

    async def ask(
        self,
        role_id: str,
        text: str,
        *,
        source_id: str = "player",
        interrupt: bool = False,
        message_role: str = "user",
        audience: str | Iterable[str] | None = None,
        whisper: bool = False,
        max_depth: int | None = None,
        speech_activation: Activation = Activation.AUTO,
        history: dict | None = None,
        meta: dict | None = None,
        idempotency_key: str = "",
        wait: bool = True,
    ) -> InteractionResult:
        """直接对角色说话并要求它开工，返回回合结果。

        interrupt=True 会在目标正忙时尝试中止其提交点前的当前回合；提交点后
        到达的抢占只报告 CancelTooLate，不会伪装成已打断。max_depth 与
        speech_activation 约束该角色本次发言的传播与听众反应。
        """
        self._require_id(role_id)
        self._require_text(text)
        if not text:
            return InteractionResult(role_id, False, "empty_text")
        merged = dict(_MESSAGE_HISTORY)
        merged.update(history or {})
        merged.update(meta or {})
        return await self.receive(
            role_id,
            {"text": text},
            source_id=source_id,
            activation=Activation.FORCE,
            interrupt=interrupt,
            message_role=message_role,
            audience=audience,
            whisper=whisper,
            max_depth=max_depth,
            speech_activation=speech_activation,
            history=merged,
            idempotency_key=idempotency_key,
            wait=wait,
        )

    async def speak(
        self,
        role_id: str,
        *,
        note: str = "",
        source_id: str = "game",
        interrupt: bool = False,
        audience: str | Iterable[str] | None = None,
        whisper: bool = False,
        max_depth: int | None = None,
        speech_activation: Activation = Activation.AUTO,
        history: dict | None = None,
        meta: dict | None = None,
        idempotency_key: str = "",
        wait: bool = True,
    ) -> InteractionResult:
        """不借助外部消息，让角色主动开工一次。

        note 是可选的触发说明（自由文本），audience/whisper 约束本次发言的
        受众与身份呈现；interrupt 语义与 ask 相同，max_depth 与
        speech_activation 约束本次发言的传播与听众反应。
        """
        self._require_id(role_id)
        if not isinstance(note, str):
            raise TypeError("note 必须是字符串")
        merged = dict(_WORLD_HISTORY)
        merged.update(history or {})
        merged.update(meta or {})
        payload = {"text": note} if note else {}
        return await self.receive(
            role_id,
            payload,
            source_id=source_id,
            activation=Activation.FORCE,
            interrupt=interrupt,
            message_role="system",
            audience=audience,
            whisper=whisper,
            max_depth=max_depth,
            speech_activation=speech_activation,
            history=merged,
            idempotency_key=idempotency_key,
            wait=wait,
        )

    async def say(
        self,
        source_id: str,
        targets: str | Iterable[str] | None,
        text: str,
        *,
        activation: Activation = Activation.NEVER,
        interrupt: bool = False,
        whisper: bool = False,
        relation: str | None = None,
        message_role: str = "system",
        max_depth: int | None = None,
        speech_activation: Activation = Activation.AUTO,
        history: dict | None = None,
        meta: dict | None = None,
        idempotency_key: str = "",
        wait: bool = True,
    ) -> tuple[InteractionResult, ...]:
        """让角色说出一句外部给定的台词并投递给受众。

        targets 是角色 id、可迭代 id 或 None（除来源外的全部在场角色）；
        whisper=True 只改变身份呈现（目标听到“有人说”），受众仍由 targets
        决定。activation 默认 NEVER（只让受众听到），AUTO/FORCE 允许受众
        据此开工；interrupt 仅与 FORCE 搭配。max_depth/speech_activation
        约束受众随后发言的传播层数与再下一层听众的反应。来源角色的自身历史
        不写入，因为这是外部权威台词而不是它的回合产出。speech kind 由
        graph 传播组件注册，minimal 预设未安装时会以 unknown_kind 拒绝。
        """
        if not isinstance(source_id, str):
            raise TypeError("source_id 必须是字符串")
        self._require_text(text)
        if interrupt and activation is not Activation.FORCE:
            raise ValueError("interrupt 仅允许与 Activation.FORCE 搭配")
        public = targets is None
        resolved = self._resolve_targets(source_id, targets)
        if not text:
            return tuple(
                InteractionResult(target, False, "empty_text")
                for target in resolved
            )
        base = dict(_SPEECH_HISTORY)
        base.update(history or {})
        base.update(meta or {})
        if relation is not None:
            base["relation"] = relation
        elif "relation" not in base:
            base["relation"] = "observer" if public else "direct"
        if whisper:
            base["visible"] = False
        self._apply_speech_controls(
            base, max_depth, speech_activation
        )
        if idempotency_key:
            base.setdefault("trace_id", idempotency_key)
        effects = [
            Effect(
                source_id=source_id,
                target_id=target,
                kind="speech",
                data={"text": text},
                message_role=message_role,
                activation=activation,
                preempt=interrupt,
                meta=dict(base),
                idempotency_key=(
                    f"{idempotency_key}:{target}" if idempotency_key else ""
                ),
            )
            for target in resolved
        ]
        recorder = _ChangeRecorder()
        recorder.attach(self._events)
        try:
            receipts = await asyncio.gather(
                *(
                    self._pipeline.submit_effect(effect, wait=wait)
                    for effect in effects
                )
            )
        finally:
            recorder.close()
        return tuple(
            self._result(target, receipt, recorder)
            for target, receipt in zip(resolved, receipts)
        )

    async def connect(
        self,
        source_id: str,
        target_id: str,
        *,
        bidirectional: bool = True,
        can_respond: bool = True,
        visible: bool = True,
        writes: str | Iterable[str] = (),
        max_effects: int = 2,
        transform: Callable | None = None,
        reason: str = "",
    ) -> None:
        """建立一条可对话通道；默认双向并允许目标回应。

        can_respond 映射通道 can_activate，visible 控制身份可见，writes 是
        允许模型写入的效果 kind，max_effects 是每回合配额。拓扑先于角色打开
        建立也合法，未知角色不会被提前拒绝。生成式发言需要传播组件
        （standard 默认包含）；权限字段由通道权限组件执行，standard 只建边，
        需要 full 或显式 enable_channel_permissions 后才拦截激活/可见性。
        """
        self._require_id(source_id, "source_id")
        self._require_id(target_id, "target_id")
        if source_id == target_id:
            raise ValueError("不能连接角色到自身")
        if self._closed:
            raise RuntimeError("GameSession 已停止")
        if isinstance(writes, str):
            write_kinds = writes
        else:
            try:
                write_kinds = tuple(str(kind) for kind in writes)
            except TypeError as exc:
                raise TypeError(
                    "writes 必须是效果 kind 或可迭代对象"
                ) from exc
        config = {
            "can_activate": can_respond,
            "visible": visible,
            "writes": write_kinds,
            "max_effects": max_effects,
        }
        if transform is not None:
            if not callable(transform):
                raise TypeError("transform 必须是可调用对象")
            config["transform"] = transform
        edge_reason = reason or "connect"
        await self._pipeline.update_edge(
            source_id, target_id, config, edge_reason
        )
        if bidirectional:
            await self._pipeline.update_edge(
                target_id, source_id, dict(config), edge_reason
            )

    async def disconnect(
        self,
        source_id: str,
        target_id: str,
        *,
        bidirectional: bool = True,
        reason: str = "",
    ) -> None:
        """删除一条通道及对应权限；默认双向删除。"""
        self._require_id(source_id, "source_id")
        self._require_id(target_id, "target_id")
        if source_id == target_id:
            raise ValueError("不能断开角色自身")
        if self._closed:
            raise RuntimeError("GameSession 已停止")
        edge_reason = reason or "disconnect"
        await self._pipeline.update_edge(
            source_id, target_id, None, edge_reason
        )
        if bidirectional:
            await self._pipeline.update_edge(
                target_id, source_id, None, edge_reason
            )

    @staticmethod
    def _require_id(value: str, name: str = "role_id") -> None:
        """校验角色 id 是非空字符串；不要求角色已经打开。"""
        if not isinstance(value, str) or not value:
            raise ValueError(f"{name} 必须是非空字符串")

    @staticmethod
    def _require_text(text: str) -> None:
        """校验输入文本是字符串。"""
        if not isinstance(text, str):
            raise TypeError("text 必须是字符串")

    @staticmethod
    def _history_meta(
        history: dict | None, meta: dict | None
    ) -> dict:
        """合并历史渲染标签与开放工作元数据；显式 meta 覆盖 history。"""
        merged = dict(history or {})
        merged.update(meta or {})
        return merged

    @staticmethod
    def _normalize_audience(
        audience: str | Iterable[str] | None,
    ) -> str | tuple[str, ...] | None:
        """把可迭代受众一次性收敛为元组，避免广播时被多个收件人共享消费。"""
        if audience is None or isinstance(audience, str):
            return audience
        try:
            return tuple(str(item) for item in audience)
        except TypeError as exc:
            raise TypeError(
                "audience 必须是角色 id 或可迭代对象"
            ) from exc

    @staticmethod
    def _attach_audience(
        meta: dict,
        audience: str | Iterable[str] | None,
        whisper: bool,
    ) -> None:
        """把定向受众与匿名标记写入 meta；没有受众时 whisper 无意义。"""
        if audience is None:
            if whisper:
                raise ValueError("whisper 需要同时指定 audience")
            return
        if isinstance(audience, str):
            targets = (audience,)
        else:
            try:
                targets = tuple(str(item) for item in audience)
            except TypeError as exc:
                raise TypeError(
                    "audience 必须是角色 id 或可迭代对象"
                ) from exc
        meta["audience"] = targets
        meta["audience_visible"] = not whisper

    @staticmethod
    def _apply_speech_controls(
        meta: dict,
        max_depth: int | None,
        speech_activation: Activation,
    ) -> None:
        """把传播深度与听众反应档位写入本回合工作元数据。"""
        if not isinstance(speech_activation, Activation):
            raise TypeError("speech_activation 必须是 Activation")
        if speech_activation is not Activation.AUTO:
            meta["speech_activation"] = speech_activation
        if max_depth is None:
            return
        if (
            isinstance(max_depth, bool)
            or not isinstance(max_depth, int)
            or max_depth < 0
        ):
            raise ValueError("max_depth 必须是非负整数")
        meta["max_depth"] = max_depth

    def _resolve_roles(
        self, roles: str | Iterable[str] | None
    ) -> tuple[str, ...]:
        """把 announce 的角色参数展开为去重角色 id 序列。"""
        if roles is None:
            return self.list_role_ids()
        if isinstance(roles, str):
            return (roles,) if roles else ()
        try:
            return tuple(
                dict.fromkeys(str(role_id) for role_id in roles)
            )
        except TypeError as exc:
            raise TypeError(
                "roles 必须是角色 id、可迭代对象或 None"
            ) from exc

    def _resolve_targets(
        self,
        source_id: str,
        targets: str | Iterable[str] | None,
    ) -> tuple[str, ...]:
        """把 say 的目标参数展开为去重角色 id 序列。"""
        if targets is None:
            return tuple(
                role_id
                for role_id in self.list_role_ids()
                if role_id != source_id
            )
        if isinstance(targets, str):
            return (targets,)
        try:
            return tuple(
                dict.fromkeys(str(item) for item in targets)
            )
        except TypeError as exc:
            raise TypeError(
                "targets 必须是角色 id、可迭代对象或 None"
            ) from exc

    @staticmethod
    def _result(
        role_id: str,
        receipt: EffectReceipt,
        recorder: _ChangeRecorder | None = None,
    ) -> InteractionResult:
        """把对话层受理回执与本次角色变更转换成开发者级结果。"""
        turn = receipt.turn_result
        changes = ()
        if recorder is not None and turn is not None:
            changes = recorder.changes_for(role_id, turn.turn_id)
        return InteractionResult(
            role_id,
            receipt.accepted,
            receipt.reason,
            turn,
            changes,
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

    def direct_speech(
        self,
        turn_id: str,
        targets: Iterable[str],
        *,
        visible: bool = False,
    ) -> None:
        """标记一个回合的定向受众与身份可见性。"""
        self._pipeline.direct_speech(turn_id, targets, visible=visible)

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