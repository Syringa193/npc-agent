"""会议路由边界：跨会话隔离、私有边、受众与私有任务静音。

双向检查跨会话、成员、私有边与当前话轮 audience/visible_to；激活请求会被
降为 NEVER 并登记 floor 候选，外部非白名单 effect 被静音。本模块不维护会话
索引，也不执行投递；可信 token 由 MeetingRuntime 在 middleware 后重新绑定。
"""

from __future__ import annotations

from dataclasses import replace

from conversation.extension.meeting.sessions import MeetingSessions
from conversation.types import Activation, Effect, EffectDrop


class SessionBoundary:
    """按会议预约、私有边与当前话轮收窄 Effect。"""

    def __init__(self, sessions: MeetingSessions) -> None:
        """绑定会话索引。"""
        self._sessions = sessions

    def route(self, effect: Effect) -> Effect | EffectDrop:
        """执行会话边界、私有边与私有任务静音规则。

        同一会话角色不能跨会或越边；当前话轮同时受 audience 与 visible_to 约束。
        请求激活只登记候选并降为 NEVER，实际开工由 floor 决定；外部输入仅允许
        perceive/speech/cancel，且一律静音。
        """
        source_scope = self._sessions.for_role(effect.source_id)
        target_scope = self._sessions.for_role(effect.target_id)
        token = effect.meta.get("_meeting_token")
        if source_scope is not None:
            if target_scope is not None and target_scope is not source_scope:
                return EffectDrop(effect, "cross_session")
            if effect.target_id not in source_scope.members:
                return EffectDrop(effect, "outside_session")
            if not source_scope.has_edge(effect.source_id, effect.target_id):
                return EffectDrop(effect, "session_edge_cut")
            stamped = replace(
                effect,
                meta={
                    **effect.meta,
                    "meeting_id": source_scope.meeting_id,
                    "_meeting_token": source_scope.token,
                },
            )
            if source_scope.current_speaker is not None:
                if effect.target_id not in source_scope.current_audience:
                    return EffectDrop(effect, "outside_audience")
                if effect.target_id not in source_scope.current_visible_to:
                    return EffectDrop(effect, "not_visible")
            if effect.kind == "activate" or effect.activation in (
                Activation.AUTO,
                Activation.FORCE,
            ):
                source_scope.request_candidate(effect.target_id)
                return replace(stamped, activation=Activation.NEVER)
            return stamped
        if target_scope is not None:
            if token == target_scope.token:
                return effect
            if effect.kind not in {"perceive", "speech", "cancel"}:
                return EffectDrop(effect, "session_private_blocked")
            return replace(effect, activation=Activation.NEVER)
        return effect


__all__ = ["SessionBoundary"]
