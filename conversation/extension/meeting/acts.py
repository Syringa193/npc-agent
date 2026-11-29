"""会议 Act 投影：把已提交回合转换为结构化 Act，并生成收件人载荷。

只做数据投影，不维护会话状态、不投递 Effect。
"""

from __future__ import annotations

import copy
from dataclasses import asdict, is_dataclass
from typing import Any

from conversation.extension.meeting.scope import MeetingScope
from conversation.extension.meeting.types import MeetingAct
from conversation.turn_events import HistoryCommitted


def action_data(action: Any) -> dict:
    """把动作对象转换为不可变的 JSON 友好摘要。"""
    if is_dataclass(action):
        return asdict(action)
    if isinstance(action, dict):
        return copy.deepcopy(action)
    return {"type": type(action).__name__, "value": repr(action)}


def build_act(
    scope: MeetingScope,
    event: HistoryCommitted,
    actions: tuple[dict[str, Any], ...],
) -> MeetingAct:
    """把一次已提交回合投影为当前话轮的 MeetingAct。

    say 与 actions 可同时存在，action-only 不算沉默；受众和可见性取自当前话轮，
    动作深拷贝后再存入 Act，避免响应观察者污染会议记录。
    """
    lines = [
        str(entry.payload["text"])
        for entry in event.patch.history
        if entry.kind == "dialogue" and entry.payload.get("text")
    ]
    say = "\n".join(lines) if lines else None
    kind = "speech" if say is not None else "action" if actions else "silence"
    return MeetingAct(
        act_id=scope.current_act_id,
        meeting_id=scope.meeting_id,
        turn_id=event.turn_id,
        ordinal=len(scope.acts) + 1,
        round_no=scope.round_no,
        speaker_id=event.role_id,
        kind=kind,
        say=say,
        audience=scope.current_audience,
        visible_to=scope.current_visible_to,
        actions=copy.deepcopy(actions),
    )


def act_payload(act: MeetingAct, visible: bool) -> dict:
    """为一个收件人生成观察载荷，不可见时彻底匿名化。

    speaker、say、actions 与 text 都按 visible 投影；不可见成员只能看到“有人”
    行为，动作列表也返回空。可见动作再次深拷贝，接收方修改不污染 Act。
    """
    if act.kind == "silence":
        text = f"{act.speaker_id}沉默" if visible else "有人沉默"
    elif act.kind == "action":
        text = (
            f"{act.speaker_id}执行动作：{list(act.actions)}"
            if visible
            else "有人执行动作"
        )
    elif visible:
        text = f"{act.speaker_id}：{act.say or ''}"
    else:
        text = "有人发言"
    return {
        "kind": "meeting_act",
        "meeting_id": act.meeting_id,
        "act_id": act.act_id,
        "ordinal": act.ordinal,
        "round_no": act.round_no,
        "speaker_id": act.speaker_id if visible else None,
        "say": act.say if visible else None,
        "actions": copy.deepcopy(list(act.actions)) if visible else [],
        "text": text,
    }


__all__ = ["act_payload", "action_data", "build_act"]
