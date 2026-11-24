"""角色间交流扩展示例：多个角色按给定顺序依次发言，后发言者看到此前记录。

它演示 extension 的合法做法：
- 自定义入站事件 MeetingRequest 走现有 submit 通道；
- 会话状态按 meeting_id 保存在侧表，不改任何共享 DTO；
- 覆盖 RoleRuntime 的激活/忙时/提交后钩子，不改 runtime 文件夹；
- 每个发言仍走 perceive effect，信息先记录后排队，提交后 transcript 更新。

边界：简单的提交后沿边传播是插件（plugins/defaults/propagation.py）；会议这种
需要自定义入站事件、共享记录和发言顺序的流程才用 extension。全局调度先后仍由
ordering 插件负责，本扩展只编排会议内部的业务顺序。
"""

from __future__ import annotations

import asyncio
import itertools
from dataclasses import dataclass, field

from conversation.runtime import ConversationRuntime
from conversation.runtime.role_runtime import RoleRuntime
from conversation.turn_events import HistoryCommitted
from conversation.types import REACT, Effect


@dataclass(frozen=True)
class MeetingRequest:
    """一次会议请求：参与者顺序、主题与可选会话标识。"""

    role_ids: tuple[str, ...]
    topic: str
    meeting_id: str = ""


@dataclass
class MeetingSession:
    """一次会议的私有记录；只存在于 extension 侧表。"""

    meeting_id: str
    topic: str
    transcript: list[str] = field(default_factory=list)


class MeetingRoleRuntime(RoleRuntime):
    """会议节点外壳：会议触发强制放行/顶替，并按会话记录发言。"""

    async def _decide_activation(self, effect: Effect) -> bool:
        """会议触发强制放行；其余交给基类闸门。"""
        if effect.meta.get("meeting_id"):
            return True
        return await super()._decide_activation(effect)

    async def _decide_busy(self, effect: Effect) -> str:
        """会议触发顶替当前工作；其余交给基类策略。"""
        if effect.meta.get("meeting_id"):
            return "replace"
        return await super()._decide_busy(effect)

    async def _after_commit(self, event: HistoryCommitted) -> None:
        """提交后把会议发言追加到对应会话记录。"""
        await super()._after_commit(event)
        meeting_id = str(event.meta.get("meeting_id", ""))
        if (
            meeting_id
            and event.response is not None
            and event.response.say
        ):
            session = self.runtime.meeting_session(meeting_id)
            if session is not None:
                session.transcript.append(
                    f"{event.role_id}: {event.response.say}"
                )


class MeetingRuntime(ConversationRuntime):
    """会议编排扩展：按会话驱动参与者，并隔离每次会议记录。"""

    _role_runtime_class = MeetingRoleRuntime

    def __init__(self, **kwargs) -> None:
        """创建会话侧表与会议互斥锁，并注册会议入站事件。"""
        self._sessions: dict[str, MeetingSession] = {}
        self._meeting_ids = itertools.count(1)
        self._meeting_lock = asyncio.Lock()
        super().__init__(**kwargs)
        self.register_inbound_handler(MeetingRequest, self._on_meeting_request)

    def meeting_session(self, meeting_id: str) -> MeetingSession | None:
        """返回指定会议的私有记录；不存在时返回 None。"""
        return self._sessions.get(meeting_id)

    async def _on_meeting_request(
        self, request: MeetingRequest
    ) -> list[str]:
        """串行执行会议并按参与者顺序投递感知，返回本次发言记录。"""
        async with self._meeting_lock:
            meeting_id = request.meeting_id or f"meeting:{next(self._meeting_ids)}"
            if meeting_id in self._sessions:
                raise ValueError(f"会议会话已存在: {meeting_id}")
            session = MeetingSession(meeting_id, request.topic)
            self._sessions[meeting_id] = session
            try:
                for role_id in request.role_ids:
                    description = self._meeting_description(session)
                    await self.perceive_role(
                        role_id=role_id,
                        payload={
                            "kind": "meeting",
                            "topic": request.topic,
                            "transcript": list(session.transcript),
                            "text": description,
                        },
                        source_id="meeting",
                        intent=REACT,
                        can_activate=True,
                        meta={"meeting_id": meeting_id},
                    )
                return list(session.transcript)
            finally:
                self._sessions.pop(meeting_id, None)

    def _meeting_description(self, session: MeetingSession) -> str:
        """把主题与此前发言渲染成下一位参与者的观察文本。"""
        if not session.transcript:
            return f"会议主题：{session.topic}"
        return (
            f"会议主题：{session.topic}\n此前发言：\n"
            + "\n".join(session.transcript)
        )
