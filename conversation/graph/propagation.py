"""信息传递：真实交付后沿出边把台词作为 speech effect 投递给邻居。

只负责“谁把哪句话传给谁”，不解释通道权限、定向受众或可见性；这些由
routing.py 的路由层修改或过滤。传播深度只用于收口环路。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from conversation.actions import Say
from conversation.turn_events import TurnAborted, TurnCompleted, TurnSettled
from conversation.types import Activation, Effect, EffectResult, EffectTarget
from conversation.role.types import HistoryEntry


class SpeechPropagation:
    """回合真实交付后沿拓扑出边传播 speech 的默认实现。"""

    def __init__(
        self,
        *,
        max_depth: int = 8,
        on_turn_delivered: Callable[[str], None] | None = None,
    ) -> None:
        """设置传播深度与可选的回合清理回调。"""
        self._max_depth = max(1, int(max_depth))
        self._on_turn_delivered = on_turn_delivered
        self._api: Any = None
        self._topology: Any = None
        self._propagating: set[str] = set()

    def install(self, api: Any) -> None:
        """注册 speech 处理器与交付后扇出。"""
        if self._api is not None:
            raise RuntimeError("SpeechPropagation 已经安装")
        self._api = api
        self._topology = api.views.topology
        api.register_effect("speech", self._receive_speech, "节点间话语")
        api.on_event(TurnCompleted, self._on_completed)
        api.on_event(TurnAborted, self._on_aborted)
        api.on_event(TurnSettled, self._on_settled)

    @staticmethod
    def _receive_speech(node: EffectTarget, effect: Effect) -> EffectResult:
        """目标节点收到话语：记录观察，并按 effect.activation 决定开工。"""
        visible = effect.meta.get("visible") is not False
        source = effect.source_id or None
        text = str(effect.data.get("text", ""))
        description = (
            f"{source}对你说：{text}"
            if visible and source
            else f"有人对你说：{text}"
        )
        node.record_observation(
            HistoryEntry(
                "observation",
                {"kind": "heard_speech", "text": description},
                source_id=source if visible else None,
                message_role="user",
                turn_id=str(
                    effect.meta.get("turn_id", effect.meta.get("origin_turn_id", ""))
                ),
            )
        )
        return EffectResult(
            request_work=effect.activation is not Activation.NEVER,
            reason="speech",
        )

    def _on_completed(self, event: TurnCompleted) -> None:
        """从真实执行结果提取台词并沿出边扇出。"""
        if event.trigger.meta.get("meeting_id"):
            self._finish(event.turn_id)
            return
        lines = [
            action.text
            for action in event.result.executed
            if isinstance(action, Say) and action.text
        ]
        if not lines:
            self._finish(event.turn_id)
            return
        try:
            depth = int(event.trigger.meta.get("depth", 0))
        except (TypeError, ValueError, OverflowError):
            self._finish(event.turn_id)
            return
        if depth < 0 or depth >= self._max_depth:
            self._finish(event.turn_id)
            return
        text = "\n".join(lines)
        deliveries = [
            self._api.deliver_effect_later(
                Effect(
                    source_id=event.role_id,
                    target_id=target_id,
                    kind="speech",
                    data={"text": text},
                    message_role="user",
                    activation=Activation.AUTO,
                    meta={
                        "turn_id": event.turn_id,
                        "depth": depth + 1,
                    },
                )
            )
            for target_id in self._targets_of(event.role_id)
        ]
        if deliveries and self._on_turn_delivered is not None:
            self._propagating.add(event.turn_id)
            self._api.spawn(self._after_delivery(event.turn_id, deliveries))
        elif not deliveries:
            self._finish(event.turn_id)

    def _on_aborted(self, event: TurnAborted) -> None:
        """中止回合释放可选清理回调；待传播任务仍由投递任务收尾。"""
        if event.turn_id not in self._propagating:
            self._finish(event.turn_id)

    def _on_settled(self, event: TurnSettled) -> None:
        """无待传播任务时清理；有任务时由 _after_delivery 收尾。"""
        if event.turn_id not in self._propagating:
            self._finish(event.turn_id)

    async def _after_delivery(self, turn_id: str, deliveries: list) -> None:
        """等待本回合传播落地后通知清理；取消时也要释放受众标记。"""
        try:
            await asyncio.gather(*deliveries, return_exceptions=True)
        finally:
            self._propagating.discard(turn_id)
            self._finish(turn_id)

    def _finish(self, turn_id: str) -> None:
        """调用可选的回合清理回调。"""
        if self._on_turn_delivered is not None:
            self._on_turn_delivered(turn_id)

    def _targets_of(self, source_id: str) -> list[str]:
        """返回出边的在场目标；通配边展开并跳过来源与未知成员。"""
        members = set(self._topology.members())
        targets: list[str] = []
        seen: set[str] = set()
        for edge in self._topology.out_edges(source_id):
            target = edge.target_id
            if target == "*":
                candidates = members
            elif target in members:
                candidates = (target,)
            else:
                continue
            for candidate in candidates:
                if candidate == source_id or candidate in seen:
                    continue
                seen.add(candidate)
                targets.append(candidate)
        return targets


__all__ = ["SpeechPropagation"]
