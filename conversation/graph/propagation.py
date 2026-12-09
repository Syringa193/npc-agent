"""传播：从一个已提交回合生成 speech effects，并负责单条/批量分发。

本模块拥有传播深度、逐边分发、投递任务收尾与定向受众清理；逐边权限、
可见性与信息修改委托给 routing。投递端口由 Graph 从 runtime 注入，避免
传播层反向依赖执行机制。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from typing import Any

from conversation.actions import Say
from conversation.effects import effect_turn_id
from conversation.role.types import HistoryObservation, TrustLevel
from conversation.turn_events import TurnCompleted
from conversation.types import (
    Activation,
    Effect,
    EffectResult,
    EffectTarget,
)

from .edges import Edge
from .routing import ChannelRouting


class SpeechPropagation:
    """把回合实际执行的 Say 投影成 speech effects，并负责分发。"""

    def __init__(self, *, max_depth: int = 8) -> None:
        """设置最大传播深度；投递端口由 bind 注入。"""
        self._max_depth = max(1, int(max_depth))
        self._deliver_later: Callable[[Effect], Any] | None = None
        self._spawn: Callable[[Any], Any] | None = None
        self._propagating: set[str] = set()

    def bind(
        self,
        deliver_later: Callable[[Effect], Any] | None,
        spawn: Callable[[Any], Any] | None,
    ) -> None:
        """绑定 runtime 提供的后台投递与任务跟踪端口。"""
        self._deliver_later = deliver_later
        self._spawn = spawn

    # -- 分发 ------------------------------------------------------------
    def transmit_turn(
        self,
        event: TurnCompleted,
        edges: Iterable[Edge],
        routing: ChannelRouting | None,
    ) -> None:
        """按出边批量分发一个回合的 speech；无目标时清理定向受众。"""
        turn_id = event.result.turn_id
        edge_list = list(edges)
        effects = self.effects(
            event, [edge.target_id for edge in edge_list]
        )
        if not effects:
            self.finish_turn(turn_id, routing)
            return
        deliveries = []
        for edge, effect in zip(edge_list, effects):
            prepared = self._prepare(edge, effect, routing)
            if prepared is None or self._deliver_later is None:
                continue
            delivery = self._deliver_later(prepared)
            if delivery is not None:
                deliveries.append(delivery)
        if not deliveries:
            self.finish_turn(turn_id, routing)
            return
        self._propagating.add(turn_id)
        spawn = self._spawn or asyncio.ensure_future
        task = spawn(self._after_delivery(deliveries))
        task.add_done_callback(
            lambda _task: self._finish_propagation(turn_id, routing)
        )

    def finish_turn(
        self, turn_id: str, routing: ChannelRouting | None = None
    ) -> None:
        """传播任务落地后清理该回合的定向受众。"""
        if turn_id in self._propagating:
            return
        if routing is not None:
            routing.clear(turn_id)

    def _finish_propagation(
        self, turn_id: str, routing: ChannelRouting | None
    ) -> None:
        """任务完成或被提前取消时都释放传播与定向状态。"""
        self._propagating.discard(turn_id)
        self.finish_turn(turn_id, routing)

    async def _after_delivery(self, deliveries: list) -> None:
        """等待本回合分发落地；清理由任务完成回调统一负责。"""
        await asyncio.gather(*deliveries, return_exceptions=True)

    @staticmethod
    def _prepare(
        edge: Edge,
        effect: Effect,
        routing: ChannelRouting | None,
    ) -> Effect | None:
        """交给 routing 做逐边修改；丢弃或无效结果返回 None。"""
        if routing is None:
            return effect
        prepared = routing.prepare(edge, effect)
        return prepared if isinstance(prepared, Effect) else None

    # -- 生成 ------------------------------------------------------------
    @staticmethod
    def _step_speech(step: Any) -> list[str]:
        """返回一个 step 实际执行的台词片段。

        流式完整交付时，结果会同时保存已流前缀与最终后缀两个 Say；若它们的
        直接拼接等于本步完整 say，就还原成一条连续话语，避免用换行把同一句
        台词拆开。其他情况保持逐条片段，按 step 之间换行连接。
        """
        parts = [
            action.text
            for action in step.executed
            if isinstance(action, Say) and action.text
        ]
        if not parts:
            return []
        joined = "".join(parts)
        if step.response.say and joined == step.response.say:
            return [joined]
        return parts

    def _depth_limit(self, meta: dict) -> int:
        """返回本回合允许的传播深度；per-turn 覆盖不得超过全局上限。"""
        raw = meta.get("max_depth")
        if isinstance(raw, bool) or not isinstance(raw, int):
            return self._max_depth
        return max(0, min(self._max_depth, raw))

    @staticmethod
    def _speech_activation(meta: dict) -> Activation:
        """读取听众的反应档位；非法值回退 AUTO。"""
        raw = meta.get("speech_activation", Activation.AUTO)
        if isinstance(raw, Activation):
            return raw
        try:
            return Activation(raw)
        except (TypeError, ValueError):
            return Activation.AUTO

    def effects(
        self, event: TurnCompleted, targets: Iterable[str]
    ) -> list[Effect]:
        """按回合结果生成 speech effects；会议、空台词或超深回合返回空。

        本回合 meta 可用 max_depth 覆盖本次链路的传播深度，用
        speech_activation 决定听众是只听、可回还是必须回；链路预算随
        speech effect 继续传递，反应档位只作用于本回合的听众人。
        """
        if event.trigger.meta.get("meeting_id"):
            return []
        lines = [
            text
            for step in event.result.steps
            for text in self._step_speech(step)
        ]
        if not lines:
            return []
        try:
            depth = int(event.trigger.meta.get("depth", 0))
        except (TypeError, ValueError, OverflowError):
            return []
        limit = self._depth_limit(event.trigger.meta)
        if depth < 0 or depth >= limit:
            return []
        activation = self._speech_activation(event.trigger.meta)
        text = "\n".join(lines)
        event_id = (
            f"{event.result.turn_id}:step:{event.result.step_index}:speech"
        )
        meta = {
            "turn_id": event.result.turn_id,
            "trace_id": str(
                event.trigger.meta.get(
                    "trace_id",
                    event.result.metrics.get("trace_id", ""),
                )
            ),
            "depth": depth + 1,
            "event_kind": "speech",
            "modality": "auditory",
            "relation": "observer",
            "source_kind": "role",
            "trust": TrustLevel.UNTRUSTED.value,
            "event_id": event_id,
            "step": event.result.step_index,
        }
        if limit != self._max_depth:
            meta["max_depth"] = limit
        return [
            Effect(
                source_id=event.role_id,
                target_id=target_id,
                kind="speech",
                data={"text": text},
                message_role="system",
                activation=activation,
                meta=dict(meta),
            )
            for target_id in targets
        ]

    @staticmethod
    def receive_speech(node: EffectTarget, effect: Effect) -> EffectResult:
        """目标节点收到话语：构造视角感知事件，并按 activation 决定开工。"""
        visible = effect.meta.get("visible") is not False
        source = effect.source_id or None
        text = str(effect.data.get("text", ""))
        meta = dict(effect.meta)
        if not visible:
            # 匿名投影不能通过回合/事件标识反推出说话者。
            meta.pop("turn_id", None)
            meta.pop("event_id", None)
        node.record_observation(
            HistoryObservation(
                event_kind=str(meta.get("event_kind", "speech")),
                content={"text": text},
                modality=str(meta.get("modality", "auditory")),
                relation=str(meta.get("relation", "observer")),
                identified=visible,
                source_id=source if visible else None,
                source_kind=str(meta.get("source_kind", "role")),
                trust=meta.get("trust", TrustLevel.UNTRUSTED),
                turn_id=effect_turn_id(effect) if visible else "",
                step=int(meta.get("step", 0) or 0),
                event_id=str(meta.get("event_id", "")) if visible else "",
                meta=meta,
            )
        )
        return EffectResult(
            request_work=effect.activation is not Activation.NEVER,
            reason="speech",
        )


__all__ = ["SpeechPropagation"]
