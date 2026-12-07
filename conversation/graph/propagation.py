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
from conversation.role.types import HistoryObservation, TrustLevel
from conversation.turn_events import TurnCompleted
from conversation.types import (
    Activation,
    Effect,
    EffectResult,
    EffectTarget,
    effect_turn_id,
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
        spawn(self._after_delivery(turn_id, deliveries, routing))

    def finish_turn(
        self, turn_id: str, routing: ChannelRouting | None = None
    ) -> None:
        """传播任务落地后清理该回合的定向受众。"""
        if turn_id in self._propagating:
            return
        if routing is not None:
            routing.clear(turn_id)

    async def _after_delivery(
        self,
        turn_id: str,
        deliveries: list,
        routing: ChannelRouting | None,
    ) -> None:
        """等待本回合分发落地，再释放定向受众标记。"""
        try:
            await asyncio.gather(*deliveries, return_exceptions=True)
        finally:
            self._propagating.discard(turn_id)
            self.finish_turn(turn_id, routing)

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
    def effects(
        self, event: TurnCompleted, targets: Iterable[str]
    ) -> list[Effect]:
        """按回合结果生成 speech effects；会议、空台词或超深回合返回空。"""
        if event.trigger.meta.get("meeting_id"):
            return []
        lines = [
            action.text
            for action in event.result.executed
            if isinstance(action, Say) and action.text
        ]
        if not lines:
            return []
        try:
            depth = int(event.trigger.meta.get("depth", 0))
        except (TypeError, ValueError, OverflowError):
            return []
        if depth < 0 or depth >= self._max_depth:
            return []
        text = "\n".join(lines)
        event_id = (
            f"{event.result.turn_id}:step:{event.result.step_index}:speech"
        )
        return [
            Effect(
                source_id=event.role_id,
                target_id=target_id,
                kind="speech",
                data={"text": text},
                message_role="system",
                activation=Activation.AUTO,
                meta={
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
                },
            )
            for target_id in targets
        ]

    @staticmethod
    def receive_speech(node: EffectTarget, effect: Effect) -> EffectResult:
        """目标节点收到话语：构造视角感知事件，并按 activation 决定开工。"""
        visible = effect.meta.get("visible") is not False
        source = effect.source_id or None
        text = str(effect.data.get("text", ""))
        meta = effect.meta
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
                turn_id=effect_turn_id(effect),
                step=int(meta.get("step", 0) or 0),
                event_id=str(meta.get("event_id", "")),
                meta=dict(meta),
            )
        )
        return EffectResult(
            request_work=effect.activation is not Activation.NEVER,
            reason="speech",
        )


__all__ = ["SpeechPropagation"]
