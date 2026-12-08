"""Studio 自有记录的编码、重放与事件窗口。

Studio 只写自己的 kinds：`submission_started` / `submission_completed` 记录
一次输入的受理与结果摘要，`studio_reveal` 记录事实揭示的新增持有者。重启时
只重放这些记录恢复提交视图与知识台账；框架记录仍由各自域拥有，Studio 只读取。
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any

from conversation.redaction import Redactor
from conversation.role.protocols import StoreProtocol
from conversation.role.types import to_jsonable

EVENT_WINDOW = 200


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


class StudioRecorder:
    """Studio 记录域的唯一写入口，并负责提交摘要与揭示的重放。"""

    def __init__(self, store: StoreProtocol) -> None:
        """绑定共享记录流并初始化空的提交投影。"""
        self._store = store
        self._submissions: list[SubmissionRecord] = []

    @property
    def submissions(self) -> tuple[SubmissionRecord, ...]:
        """返回按开始顺序排列的提交摘要。"""
        return tuple(self._submissions)

    def reset(self) -> None:
        """清空内存投影；记录流由调用方负责清空。"""
        self._submissions = []

    def latest_seq(self) -> int:
        """返回记录流当前最大序号；空流为 0。"""
        records = self._store.read()
        return records[-1].seq if records else 0

    def rebuild(self) -> tuple[tuple[str, tuple[str, ...]], ...]:
        """重放提交摘要，并按序返回事实揭示供台账应用。"""
        records = self._store.read()
        completed = {
            str(record.data.get("id")): record.data
            for record in records
            if record.kind == "submission_completed"
        }
        submissions: list[SubmissionRecord] = []
        reveals: list[tuple[str, tuple[str, ...]]] = []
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
        self._submissions = submissions
        return tuple(reveals)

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
        """记录一次输入的最终摘要，并同步到内存投影。"""
        self._store.append("submission_completed", record.to_dict())
        self._submissions.append(record)

    def reveal(self, fact_id: str, holders: tuple[str, ...]) -> None:
        """记录一次事实揭示及其本次新增持有者。"""
        self._store.append(
            "studio_reveal",
            {"fact_id": fact_id, "holders": list(holders)},
        )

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
        """从 turn_completed 记录投影 step 摘要，供 Studio 分步展示。

        每条完成记录携带聚合结果与 steps；旧记录没有 steps 时退化为该结果
        本身。只保留展示所需字段，避免把上下文块与完整动作复制进快照。
        调用方可传入已读取的记录，与事件窗口共用同一次快照读取。
        """
        steps: list[dict[str, Any]] = []
        source = self._store.read() if records is None else records
        for record in source:
            if record.kind not in {"turn_completed", "turn_aborted"}:
                continue
            data = record.data if isinstance(record.data, dict) else {}
            result = data.get("result")
            if isinstance(result, dict):
                entries = result.get("steps") or (result,)
            elif record.kind == "turn_aborted":
                entries = data.get("steps") or ()
            else:
                continue
            for step in entries:
                if not isinstance(step, dict):
                    continue
                metrics = (
                    step.get("metrics")
                    if isinstance(step.get("metrics"), dict)
                    else {}
                )
                response = (
                    step.get("response")
                    if isinstance(step.get("response"), dict)
                    else {}
                )
                steps.append(
                    {
                        "turn_id": step.get("turn_id", ""),
                        "turn_seq": step.get("turn_seq", 0),
                        "role_id": step.get("role_id", ""),
                        "step_index": step.get("step_index", 0),
                        "say": response.get("say"),
                        "spoke": bool(step.get("spoke", False)),
                        "partial": metrics.get("partial", ""),
                        "action_count": len(step.get("executed") or ()),
                        "effect_count": len(step.get("effects") or ()),
                        "usage": copy.deepcopy(metrics.get("usage") or {}),
                        "model": metrics.get("model", ""),
                        "trace_id": metrics.get(
                            "trace_id", data.get("trace_id", "")
                        ),
                        "aborted": record.kind == "turn_aborted",
                    }
                )
        return steps[-limit:], len(steps)
