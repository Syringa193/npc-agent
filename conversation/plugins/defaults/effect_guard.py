"""模型效果守卫：按来源通道限制可写 kind，并执行每回合效果配额。

只有 TurnRunner 盖上 origin_turn_id 的模型效果受本插件约束；游戏与插件
直接投递的可信 effect 没有该标记，默认 bypass。边权限与可见性不由本插件处理。
"""

from __future__ import annotations

from typing import Any

from conversation.types import Effect, EffectDrop
from conversation.turn_events import TurnAborted, TurnCompleted


class EffectGuardPlugin:
    """限制模型声明效果的写入种类与来源/目标/回合配额。"""

    def __init__(self, *, permissions: dict[tuple[str, str], dict]) -> None:
        """保存通道权限表与已使用配额。"""
        self._permissions = permissions
        self._used: dict[tuple[str, str, str], int] = {}

    def install(self, api: Any) -> None:
        """注册效果路由守卫与回合结束清理。"""
        api.register_route_middleware(self._route)
        api.on_event(TurnCompleted, self._release)
        api.on_event(TurnAborted, self._release)

    def _permission(self, source: str, target: str) -> dict | None:
        """取精确权限条目；不存在时回退到该源的通配权限。"""
        return self._permissions.get((source, target)) or self._permissions.get(
            (source, "*")
        )

    def _route(self, effect: Effect) -> Effect | EffectDrop:
        """拒绝越权 kind 或超配额效果；可信效果直接放行。"""
        origin_turn_id = str(effect.meta.get("origin_turn_id", ""))
        if not origin_turn_id:
            return effect
        permission = self._permission(effect.source_id, effect.target_id)
        if permission is None or effect.kind not in permission["writes"]:
            return EffectDrop(effect, "effect_not_allowed")
        key = (effect.source_id, effect.target_id, origin_turn_id)
        used = self._used.get(key, 0)
        if used >= permission["max_effects"]:
            return EffectDrop(effect, "too_many_effects")
        self._used[key] = used + 1
        return effect

    def _release(self, event: Any) -> None:
        """回合结束后释放该回合的来源效果配额。"""
        turn_id = event.turn_id
        for key in [key for key in self._used if key[2] == turn_id]:
            self._used.pop(key, None)
