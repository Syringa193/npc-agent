"""参考定向发言插件：用 route middleware 实现 audience，核心不内置私聊。

核心话语传播只沿纯通道边扇出，不认识"私聊/定向"。本插件演示如何在不改
核心的前提下，用表层 route 接缝做受众过滤：
- direct(turn_id, targets)：游戏/插件标记某回合的话语只给指定目标；
- route 中间件：被标记的回合，丢弃非目标边，并把送达消息设为 visible=False
  （隐藏来源名，目标只看到"有人对你说"）。未标记的回合照常公开传播。

标记时机：订阅 TurnStarted 拿到 turn_id 后调用 direct()，传播发生在提交后，
因此标记一定先于 route。受众语义完全由本插件解释，核心零改动。
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from npc_agent.conversation.graph.messages import SpeechMessage


class AudiencePlugin:
    def __init__(self) -> None:
        self._directed: dict[str, set[str]] = {}

    def install(self, api: Any) -> None:
        api.register_route_middleware(self._route)

    def direct(self, turn_id: str, targets) -> None:
        """标记一个回合的话语受众；targets 为空集合表示谁都不给（沉默扇出）。"""
        self._directed[turn_id] = set(targets)

    def clear(self, turn_id: str) -> None:
        self._directed.pop(turn_id, None)

    def _route(self, edge: Any, message: Any) -> Any | None:
        if not isinstance(message, SpeechMessage):
            return message
        allowed = self._directed.get(message.turn_id)
        if allowed is None:
            return message  # 未标记：公开传播
        if edge.target_id not in allowed:
            return None  # 非目标：丢弃
        return replace(message, visible=False)  # 私聊：隐藏来源名