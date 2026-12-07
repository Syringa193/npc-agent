"""会议观察日志：Act 投影、meeting_* 记录持久化与按会议重放。

投影函数把已提交回合转换为结构化 Act 并生成收件人载荷；MeetingRecorder 是会议域
在共享 StoreProtocol 上的编码/投影门面，拥有从 runtime 事件到 Act 的桥接，在权威点
落 meeting_* 记录，使一条记录流即可重放会议转录与终态。记录失败只记日志，不阻断会议。
"""

from __future__ import annotations

import copy
import logging
from dataclasses import asdict, is_dataclass
from typing import Any

from conversation.graph.subgraph import GraphScope
from conversation.role.protocols import StoreProtocol
from conversation.role.types import HistoryEntry, Record, to_jsonable
from conversation.turn_events import HistoryCommitted, ResponseParsed
from conversation.types import EventStream

from .meeting_scope import MeetingScope, MeetingSessions
from .meeting_types import MeetingAct, MeetingActCommitted, MeetingLimits, MeetingSnapshot

log = logging.getLogger(__name__)


def action_data(action: Any) -> dict:
    """把动作对象转换为不可变的 JSON 友好摘要。"""
    if is_dataclass(action):
        return asdict(action)
    if isinstance(action, dict):
        return copy.deepcopy(action)
    return {"type": type(action).__name__, "value": repr(action)}


def _history_entries(event: HistoryCommitted) -> list[HistoryEntry]:
    """按更新顺序展开已提交补丁中的历史条目。"""
    entries: list[HistoryEntry] = []
    for update in event.patch.updates:
        if update.field != "history":
            continue
        value = update.value
        if isinstance(value, HistoryEntry):
            entries.append(value)
        elif isinstance(value, (list, tuple)):
            entries.extend(
                entry for entry in value if isinstance(entry, HistoryEntry)
            )
    return entries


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
        entry.text
        for entry in _history_entries(event)
        if entry.lane == "assistant"
        and entry.kind in {"speech", "dialogue"}
        and entry.text
    ]
    say = "\n".join(lines) if lines else None
    kind = "speech" if say is not None else "action" if actions else "silence"
    act_id = (
        scope.current_act_id
        if event.step_index == 0
        else f"{scope.current_act_id}:step:{event.step_index}"
    )
    return MeetingAct(
        act_id=act_id,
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
        step_index=event.step_index,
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


class MeetingRecorder:
    """会议记录与重放的唯一域门面：事件桥 + 持久化 + 投影读取。"""

    def __init__(
        self,
        records: StoreProtocol,
        sessions: MeetingSessions,
        events: EventStream,
    ) -> None:
        """绑定共享记录流、会话索引与事件流，并订阅 Act 桥接事件。"""
        self._records = records
        self._sessions = sessions
        self._events = events
        self._unsubscribers = [
            events.on_event(ResponseParsed, self._on_response_parsed),
            events.on_event(HistoryCommitted, self._on_history_committed),
        ]

    def close(self) -> None:
        """撤销 Act 桥接订阅。"""
        for unsubscribe in self._unsubscribers:
            unsubscribe()
        self._unsubscribers.clear()

    # -- Act 事件桥 --------------------------------------------------------
    async def _on_response_parsed(self, event: ResponseParsed) -> None:
        """记录当前话轮已解析动作，供提交后的 Act 使用。"""
        scope = self._sessions.for_role(event.role_id)
        if scope is None or scope.current_speaker != event.role_id:
            return
        scope.current_actions = tuple(
            action_data(action) for action in event.response.actions
        )
        scope.current_actions_step = event.step_index
        scope.current_has_tools = bool(event.has_tools)
        scope.current_tools_step = event.step_index

    async def _on_history_committed(self, event: HistoryCommitted) -> None:
        """把当前话轮的提交结果投影为 Act，落记录并发布深拷贝事件。

        token、speaker 与 open 状态必须同时匹配，避免迟到提交写入新话轮；
        act_id 去重后才记录与发布，动作-only 与沉默都能被准确记录。
        """
        scope = self._sessions.for_token(event.trigger.meta.get("_meeting_token"))
        if scope is None or scope.status != "open":
            return
        if event.role_id != scope.current_speaker:
            return
        actions = (
            scope.current_actions
            if not event.partial
            and scope.current_actions_step == event.step_index
            else ()
        )
        act = build_act(scope, event, actions)
        if (
            act.kind == "silence"
            and scope.current_tools_step == event.step_index
            and scope.current_has_tools
        ):
            # 纯工具步是内部动作，不应在会议转录里留下一次“沉默”。
            return
        if scope.append_act(act):
            self.record_act(act)
            await self._events.emit(MeetingActCommitted(copy.deepcopy(act)))

    # -- 权威记录点 --------------------------------------------------------
    def record_opened(self, scope: MeetingScope) -> None:
        """记录会议创建与初始成员、限制。"""
        self._record(
            "meeting_opened",
            {
                "meeting_id": scope.meeting_id,
                "topic": scope.topic,
                "members": list(scope.members),
                "limits": asdict(scope.limits),
                "priority": scope.priority,
            },
        )

    def record_act(self, act: MeetingAct) -> None:
        """记录一条已提交会议行为。"""
        self._record(
            "meeting_act",
            {"meeting_id": act.meeting_id, "act": asdict(act)},
        )

    def record_member(
        self, meeting_id: str, role_id: str, joined: bool, reason: str = ""
    ) -> None:
        """记录外界成员加入或退出。"""
        self._record(
            "meeting_member",
            {
                "meeting_id": meeting_id,
                "role_id": role_id,
                "action": "joined" if joined else "left",
                "reason": reason,
            },
        )

    def record_edge(
        self,
        meeting_id: str,
        source_id: str,
        target_id: str,
        cut: bool,
        reason: str = "",
    ) -> None:
        """记录外界会话私有边剪断或恢复。"""
        self._record(
            "meeting_edge",
            {
                "meeting_id": meeting_id,
                "source_id": source_id,
                "target_id": target_id,
                "cut": cut,
                "reason": reason,
            },
        )

    def record_finished(self, snapshot: MeetingSnapshot) -> None:
        """记录会议终态、原因与最终轮次。"""
        self._record(
            "meeting_finished",
            {
                "meeting_id": snapshot.meeting_id,
                "status": snapshot.status,
                "reason": snapshot.reason,
                "round_no": snapshot.round_no,
            },
        )

    def record_recovered(self, meeting_id: str, status: str) -> None:
        """记录启动对账结论，避免未完结会议被重复上报。"""
        self._record(
            "meeting_recovered",
            {
                "meeting_id": meeting_id,
                "status": status,
                "reason": "startup_reconcile",
            },
        )

    def unfinished_meetings(self) -> list[str]:
        """按记录投影返回已开启但未结束、也未对账的会议 id。"""
        opened = {
            str(record.data.get("meeting_id", ""))
            for record in self._records.read(kind="meeting_opened")
            if isinstance(record.data, dict)
        }
        closed = {
            str(record.data.get("meeting_id", ""))
            for kind in ("meeting_finished", "meeting_recovered")
            for record in self._records.read(kind=kind)
            if isinstance(record.data, dict)
        }
        opened.discard("")
        closed.discard("")
        return sorted(opened - closed)

    def _record(self, kind: str, data: dict[str, Any]) -> None:
        """尽力落一条会议记录；失败只记日志，不阻断会议。"""
        try:
            self._records.append(kind, to_jsonable(data))
        except Exception:
            log.exception("会议记录失败: %s", kind)

    # -- 投影读取与重放 ----------------------------------------------------
    def records(self, meeting_id: str) -> list[Record]:
        """返回属于指定会议的全部记录（审计用）。

        按 meeting_* kind 走索引读取再按 seq 归并，不全量解析记录流。
        """
        selected = [
            record
            for kind in (
                "meeting_opened",
                "meeting_member",
                "meeting_edge",
                "meeting_act",
                "meeting_finished",
                "meeting_recovered",
            )
            for record in self._records.read(kind=kind)
            if isinstance(record.data, dict)
            and record.data.get("meeting_id") == meeting_id
        ]
        selected.sort(key=lambda record: record.seq)
        return selected

    def rebuild(self, meeting_id: str) -> MeetingSnapshot | None:
        """按记录流重放会议快照；无创建记录时返回 None。

        折叠 opened/member/edge/act/finished/recovered 重建成员、私有边、
        转录与终态；attempted/requested 与当前话轮是瞬时 floor 状态，不在
        重放中恢复。round_no 优先取终态记录值（空轮不产生 Act，从 Act 推导
        会少计）；被对账补偿的悬空会议重放为 interrupted，不伪装仍开放。
        """
        opened: dict[str, Any] | None = None
        finished: dict[str, Any] | None = None
        recovered: dict[str, Any] | None = None
        acts: list[MeetingAct] = []
        members: list[str] = []
        graph: GraphScope | None = None
        for record in self.records(meeting_id):
            data = record.data
            if record.kind == "meeting_opened":
                opened = data
                members = list(data.get("members", ()))
                graph = GraphScope(members)
            elif record.kind == "meeting_member" and graph is not None:
                role_id = data["role_id"]
                if data["action"] == "joined":
                    if role_id not in members:
                        members.append(role_id)
                        graph.add_member(role_id)
                else:
                    members = [m for m in members if m != role_id]
                    graph.remove_member(role_id)
            elif record.kind == "meeting_edge" and graph is not None:
                if data["cut"]:
                    graph.cut(data["source_id"], data["target_id"])
                else:
                    graph.restore(data["source_id"], data["target_id"])
            elif record.kind == "meeting_act":
                acts.append(_act_from_data(data["act"]))
            elif record.kind == "meeting_finished":
                finished = data
            elif record.kind == "meeting_recovered":
                recovered = data
        if opened is None or graph is None:
            return None
        recorded_round = (finished or {}).get("round_no")
        round_no = (
            recorded_round
            if isinstance(recorded_round, int)
            and not isinstance(recorded_round, bool)
            else max((act.round_no for act in acts), default=1)
        )
        if finished is not None:
            status, reason = finished["status"], finished["reason"]
        elif recovered is not None:
            status, reason = "interrupted", str(
                recovered.get("reason", "startup_reconcile")
            )
        else:
            status, reason = "open", ""
        return MeetingSnapshot(
            meeting_id=meeting_id,
            topic=opened["topic"],
            members=tuple(members),
            acts=tuple(acts),
            round_no=round_no,
            attempted=(),
            requested=(),
            status=status,
            reason=reason,
            limits=MeetingLimits(**opened.get("limits", {})),
            edges=graph.edges(),
            priority=int(opened.get("priority", 0)),
        )


def _act_from_data(data: dict[str, Any]) -> MeetingAct:
    """从记录数据解码一条会议行为。"""
    return MeetingAct(
        act_id=data["act_id"],
        meeting_id=data["meeting_id"],
        turn_id=data["turn_id"],
        ordinal=data["ordinal"],
        round_no=data["round_no"],
        speaker_id=data["speaker_id"],
        kind=data["kind"],
        say=data.get("say"),
        audience=tuple(data.get("audience", ())),
        visible_to=tuple(data.get("visible_to", ())),
        actions=tuple(data.get("actions", ())),
        step_index=int(data.get("step_index", 0)),
    )


__all__ = ["MeetingRecorder", "act_payload", "action_data", "build_act"]
