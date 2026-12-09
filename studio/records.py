"""Studio 自有记录的编码、重放与事件窗口。

Studio 只写自己的 kinds：`submission_started` / `submission_completed` 记录
一次输入的受理与结果摘要，`studio_reveal` 记录事实揭示的新增持有者。重启时
只重放这些记录恢复提交视图与知识台账；框架记录仍由各自域拥有，Studio 只读取。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from conversation.role.protocols import StoreProtocol
from conversation.role.types import to_jsonable
from studio.redaction import Redactor

EVENT_WINDOW = 200
SUBMISSION_MEMORY_LIMIT = 500
CHANGE_MEMORY_LIMIT = 200


@dataclass(frozen=True)
class SubmissionRecord:
    """一次 Studio 输入的可观测提交摘要。"""

    id: str
    audience: str
    text: str
    status: str
    result_count: int
    event_count: int
    output_count: int
    created_at: float

    def to_dict(self) -> dict[str, Any]:
        """导出提交摘要。"""
        return {
            "id": self.id,
            "audience": self.audience,
            "text": self.text,
            "status": self.status,
            "result_count": self.result_count,
            "event_count": self.event_count,
            "output_count": self.output_count,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class ChangeRecord:
    """一次高层回执中的角色字段变更，供工作台持久展示。"""

    role_id: str
    field: str
    value: Any
    accepted: bool
    reason: str = ""
    created_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        """导出为 UI 可消费的字典。"""
        return {
            "role_id": self.role_id,
            "field": self.field,
            "value": to_jsonable(self.value),
            "accepted": self.accepted,
            "reason": self.reason,
            "created_at": self.created_at,
        }


class StudioRecorder:
    """Studio 记录域的唯一写入口，并负责提交摘要、揭示与变化的投影。"""

    def __init__(self, store: StoreProtocol) -> None:
        """绑定共享记录流并初始化空的提交投影。"""
        self._store = store
        self._submissions: list[SubmissionRecord] = []
        self._submission_total = 0
        self._changes: list[ChangeRecord] = []
        self._change_total = 0

    @property
    def submissions(self) -> tuple[SubmissionRecord, ...]:
        """返回按开始顺序排列的提交摘要。"""
        return tuple(self._submissions)

    @property
    def submission_total(self) -> int:
        """返回记录流中的提交总数；内存只保留最近窗口。"""
        return self._submission_total

    @property
    def changes(self) -> tuple[ChangeRecord, ...]:
        """返回最近的字段变化。"""
        return tuple(self._changes)

    @property
    def change_total(self) -> int:
        """返回记录流中的变化总数；内存只保留最近窗口。"""
        return self._change_total

    def reset(self) -> None:
        """清空内存投影；记录流由调用方负责清空。"""
        self._submissions = []
        self._submission_total = 0
        self._changes = []
        self._change_total = 0

    def latest_seq(self) -> int:
        """返回记录流当前最大序号；空流为 0。

        内置存储提供 O(1) 的 `latest_seq`，避免每次提交都全量读取记录流；
        自定义存储未提供时才回退到末端读取。
        """
        latest = getattr(self._store, "latest_seq", None)
        if isinstance(latest, int) and not isinstance(latest, bool):
            return latest
        records = self._store.read()
        return records[-1].seq if records else 0

    def rebuild(
        self,
    ) -> tuple[
        tuple[tuple[str, tuple[str, ...]], ...],
        tuple[ChangeRecord, ...],
    ]:
        """重放提交摘要、事实揭示与字段变化。"""
        records = self._store.read()
        completed = {
            str(record.data.get("id")): record.data
            for record in records
            if record.kind == "submission_completed"
        }
        submissions: list[SubmissionRecord] = []
        reveals: list[tuple[str, tuple[str, ...]]] = []
        changes: list[ChangeRecord] = []
        for record in records:
            if record.kind == "submission_started":
                data = record.data
                done = completed.get(str(data.get("id")), {})
                submissions.append(
                    SubmissionRecord(
                        id=str(data.get("id", "")),
                        audience=str(data.get("audience", "")),
                        text=str(data.get("text", "")),
                        status=str(done.get("status", "submitted")),
                        result_count=int(done.get("result_count", 0)),
                        event_count=int(done.get("event_count", 0)),
                        output_count=int(done.get("output_count", 0)),
                        created_at=float(data.get("created_at", 0.0)),
                    )
                )
            elif record.kind == "studio_reveal":
                fact_id = record.data.get("fact_id")
                holders = record.data.get("holders")
                if not isinstance(fact_id, str) or not isinstance(holders, list):
                    continue
                if not all(isinstance(holder, str) for holder in holders):
                    continue
                reveals.append((fact_id, tuple(holders)))
            elif record.kind == "studio_change":
                data = record.data
                role_id = data.get("role_id")
                field = data.get("field")
                accepted = data.get("accepted")
                if (
                    not isinstance(role_id, str)
                    or not isinstance(field, str)
                    or not isinstance(accepted, bool)
                ):
                    continue
                changes.append(
                    ChangeRecord(
                        role_id=role_id,
                        field=field,
                        value=to_jsonable(data.get("value")),
                        accepted=accepted,
                        reason=str(data.get("reason", "")),
                        created_at=float(data.get("created_at", 0.0)),
                    )
                )
        self._submission_total = len(submissions)
        self._submissions = submissions[-SUBMISSION_MEMORY_LIMIT:]
        self._change_total = len(changes)
        self._changes = changes[-CHANGE_MEMORY_LIMIT:]
        return tuple(reveals), tuple(changes)

    def submission_started(
        self,
        submission_id: str,
        audience: str,
        text: str,
        created_at: float,
    ) -> None:
        """记录一次输入开始受理。"""
        self._store.append(
            "submission_started",
            {
                "id": submission_id,
                "audience": audience,
                "text": text,
                "created_at": created_at,
            },
        )

    def submission_completed(self, record: SubmissionRecord) -> None:
        """记录一次输入的最终摘要，并同步到内存窗口。"""
        self._store.append("submission_completed", record.to_dict())
        self._submissions.append(record)
        self._submission_total += 1
        if len(self._submissions) > SUBMISSION_MEMORY_LIMIT:
            del self._submissions[: -SUBMISSION_MEMORY_LIMIT]

    def reveal(self, fact_id: str, holders: tuple[str, ...]) -> None:
        """记录一次事实揭示及其本次新增持有者。"""
        self._store.append(
            "studio_reveal",
            {"fact_id": fact_id, "holders": list(holders)},
        )

    def change(
        self,
        role_id: str,
        field: str,
        value: Any,
        accepted: bool,
        reason: str,
        created_at: float,
    ) -> None:
        """记录一次角色字段变更，并同步到内存窗口。"""
        record = ChangeRecord(role_id, field, value, accepted, reason, created_at)
        self._store.append("studio_change", record.to_dict())
        self._changes.append(record)
        self._change_total += 1
        if len(self._changes) > CHANGE_MEMORY_LIMIT:
            del self._changes[: -CHANGE_MEMORY_LIMIT]

    def events(
        self,
        after_seq: int = 0,
        *,
        records: list[Any] | None = None,
        redactor: Redactor | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """返回窗口内的事件投影与窗口起点的记录总数。

        先取得 `after_seq` 之后的全部记录以获得准确总数，再保留末尾
        EVENT_WINDOW 条；UI 只需最近事件，完整记录仍由导出提供。调用方可在
        同一次快照中传入已读取的记录与脱敏器，避免重复全量读取。
        """
        all_records = self._store.read() if records is None else records
        window = [
            record for record in all_records if record.seq > after_seq
        ]
        if redactor is None:
            redactor = Redactor()
            for record in all_records:
                redactor.learn(record.data)
        return (
            [
                {
                    "sequence": record.seq,
                    "name": record.kind,
                    "type": record.kind,
                    "data": redactor.redact(to_jsonable(record.data)),
                }
                for record in window[-EVENT_WINDOW:]
            ],
            len(window),
        )

    def steps(
        self, limit: int = 200, *, records: list[Any] | None = None
    ) -> tuple[list[dict[str, Any]], int]:
        """从 per-step 记录折叠 step 摘要，供 Studio 分步展示。

        以 role_patch_committed 为提交锚点：step_prepared 提供计划指标与台词
        兜底，step_partial 提供部分台词，msg_append 中的 speech/action 自身观察
        提供实际提交与执行事实，turn_usage 提供用量；terminal 记录只提供回合
        是否中止。只保留展示所需字段，避免把上下文块与完整动作复制进快照。
        调用方可传入已读取的记录，与事件窗口共用同一次快照读取。
        """
        source = self._store.read() if records is None else records
        turns: dict[str, dict[str, Any]] = {}
        terminals: dict[str, str] = {}
        prepared: dict[tuple[str, str, int], dict[str, Any]] = {}
        partial: dict[tuple[str, str, int], dict[str, Any]] = {}
        usage: dict[tuple[str, str, int], dict[str, Any]] = {}
        commits: dict[tuple[str, str, int], dict[str, Any]] = {}
        observations: dict[tuple[str, str, int], dict[str, Any]] = {}
        order: list[tuple[str, str, int]] = []

        for record in source:
            data = record.data if isinstance(record.data, dict) else {}
            kind = record.kind
            turn_id = data.get("turn_id")
            role_id = data.get("role_id")
            if kind == "turn_started" and isinstance(turn_id, str):
                turns[turn_id] = {
                    "turn_seq": data.get("turn_seq", 0),
                    "trace_id": data.get("trace_id", ""),
                }
                continue
            if kind in {"turn_completed", "turn_aborted"} and isinstance(
                turn_id, str
            ):
                terminals[turn_id] = kind
                continue
            if kind == "msg_append":
                entry = data.get("entry")
                if not isinstance(entry, dict) or not isinstance(role_id, str):
                    continue
                entry_turn = entry.get("turn_id")
                entry_step = entry.get("step")
                if (
                    not isinstance(entry_turn, str)
                    or not isinstance(entry_step, int)
                    or isinstance(entry_step, bool)
                ):
                    continue
                key = (role_id, entry_turn, entry_step)
                bucket = observations.setdefault(
                    key,
                    {"say": None, "action_count": 0, "effect_count": 0},
                )
                entry_kind = entry.get("kind")
                if (
                    entry_kind == "speech"
                    and entry.get("lane") == "assistant"
                ):
                    payload = entry.get("payload")
                    text = (
                        payload.get("text")
                        if isinstance(payload, dict)
                        else None
                    )
                    if isinstance(text, str) and text:
                        bucket["say"] = text
                elif entry_kind == "action" and entry.get("relation") == "self":
                    event_id = entry.get("event_id")
                    event_id = event_id if isinstance(event_id, str) else ""
                    if ":effect:" in event_id:
                        bucket["effect_count"] += 1
                    elif ":action:" in event_id:
                        bucket["action_count"] += 1
                continue
            if not isinstance(turn_id, str) or not isinstance(role_id, str):
                continue
            if kind == "turn_usage":
                step = data.get("step")
                if isinstance(step, int) and not isinstance(step, bool):
                    usage[(role_id, turn_id, step)] = data
                continue
            step = data.get("step")
            if not isinstance(step, int) or isinstance(step, bool):
                continue
            key = (role_id, turn_id, step)
            if kind == "step_prepared":
                prepared[key] = data
            elif kind == "step_partial":
                partial[key] = data
            elif kind == "role_patch_committed":
                if key not in commits:
                    order.append(key)
                commits[key] = data

        steps: list[dict[str, Any]] = []
        for role_id, turn_id, step_index in order:
            commit = commits[(role_id, turn_id, step_index)]
            prepared_data = prepared.get((role_id, turn_id, step_index), {})
            product = prepared_data.get("product")
            commands = product.get("commands") if isinstance(product, dict) else {}
            commands = commands if isinstance(commands, dict) else {}
            partial_data = partial.get((role_id, turn_id, step_index), {})
            observed = observations.get((role_id, turn_id, step_index), {})
            say = observed.get("say")
            if say is None:
                say = partial_data.get("say")
            if say is None:
                say = commands.get("say")
            metrics = prepared_data.get("metrics")
            metrics = metrics if isinstance(metrics, dict) else {}
            usage_data = usage.get((role_id, turn_id, step_index), {})
            turn = turns.get(turn_id, {})
            steps.append(
                {
                    "turn_id": turn_id,
                    "turn_seq": turn.get("turn_seq", 0),
                    "role_id": role_id,
                    "step_index": step_index,
                    "say": say,
                    "spoke": bool(say),
                    "partial": (
                        commit.get("partial")
                        or partial_data.get("reason")
                        or metrics.get("partial", "")
                    ),
                    "action_count": int(observed.get("action_count", 0)),
                    "effect_count": int(observed.get("effect_count", 0)),
                    "usage": {
                        "prompt_tokens": usage_data.get("prompt_tokens", 0),
                        "completion_tokens": usage_data.get(
                            "completion_tokens", 0
                        ),
                        "total_tokens": usage_data.get("total_tokens", 0),
                        "cache_read_tokens": usage_data.get(
                            "cache_read_tokens", 0
                        ),
                        "cache_write_tokens": usage_data.get(
                            "cache_write_tokens", 0
                        ),
                        "cost": usage_data.get("cost", 0.0),
                    },
                    "model": usage_data.get("model") or metrics.get("model", ""),
                    "trace_id": usage_data.get("trace_id")
                    or turn.get("trace_id", ""),
                    "aborted": terminals.get(turn_id) == "turn_aborted",
                }
            )
        return steps[-limit:], len(steps)
