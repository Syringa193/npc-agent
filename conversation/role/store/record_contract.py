"""记录配对规范：每个 kind 的域归属、用途分类与写/读配对声明。

Store 本体只认识 seq/kind/data，不解释内容；本模块是各域编码门面与投影之间
的契约清单。它规定哪些 kind 参与内部状态恢复（STATE，必须有配对投影且写读
对应）、哪些只是观测事实（AUDIT，只由事件窗口/trace/审计查询泛读，不得被
恢复投影消费）、哪些是可重建的派生侧车（DERIVED，非权威）。

新增 kind 时必须在此登记写入口与读取方；契约测试据此校验生产代码写出的每个
kind 都已登记，且恢复投影只消费 STATE/DERIVED kind。
"""

from __future__ import annotations

from conversation.role.types import RecordCategory, RecordKindSpec

RECORD_KINDS: dict[str, RecordKindSpec] = {}


def _register(
    kind: str,
    domain: str,
    category: RecordCategory,
    writer: str,
    reader: str,
) -> None:
    """登记一个 kind；重复登记立即报错。"""
    if kind in RECORD_KINDS:
        raise ValueError(f"记录 kind 重复登记: {kind}")
    RECORD_KINDS[kind] = RecordKindSpec(kind, domain, category, writer, reader)


_S = RecordCategory.STATE
_A = RecordCategory.AUDIT
_D = RecordCategory.DERIVED

# -- role 域：RoleStore 编码 ↔ _Projection 重放 ---------------------------
_register("role_opened", "role", _S, "RoleStore.load", "RoleStore._Projection")
_register("role_snapshot", "role", _S, "RoleStore.save", "RoleStore._Projection")
_register(
    "msg_append", "role", _S, "RoleStore.save",
    "RoleStore._Projection / detect_committed_steps",
)
_register("role_update", "role", _A, "RoleStore.save", "RoleStore.records 审计")
_register(
    "role_checkpoint", "role", _D,
    "RoleStore.checkpoint（侧车伪 kind：写文件不入记录流）",
    "RoleStore._read_checkpoint（读文件）",
)

# -- runtime 域：准入/回合/效果/用量账本 ↔ recovery 投影 ------------------
_register("turn_ticket", "runtime", _S, "RoleRuntime._admit", "project_turn_ledger")
_register("turn_started", "runtime", _S, "Turn._run", "project_turn_ledger + StudioRecorder.steps")
_register("turn_built", "runtime", _A, "Turn._run_agent", "事件窗口 + trace_records")
_register(
    "role_patch_committed", "runtime", _S,
    "Turn.commit_step/Turn._commit_spoken_partial", "project_turn_ledger",
)
_register(
    "turn_completed", "runtime", _S,
    "Turn._finish_turn", "project_turn_ledger + StudioRecorder.steps",
)
_register(
    "turn_aborted", "runtime", _S,
    "Turn._emit_aborted", "project_turn_ledger + StudioRecorder.steps",
)
_register(
    "turn_recovered", "runtime", _S,
    "SingleRuntime._ensure_recovered",
    "project_turn_ledger + fold_restart_intents",
)
_register(
    "activation_pending", "runtime", _S,
    "RoleRuntime._record_pending", "project_turn_ledger",
)
_register(
    "activation_pending_cleared", "runtime", _S,
    "RoleRuntime._clear_pending/_release_pending", "project_turn_ledger",
)
_register(
    "ticket_canceled", "runtime", _S,
    "RoleRuntime._record_ticket_canceled", "project_turn_ledger",
)
_register(
    "turn_usage", "runtime", _S,
    "SingleRuntime.record_usage", "_load_usage_ledger + StudioRecorder.steps",
)
_register(
    "effect_intent", "runtime", _S,
    "SingleRuntime._deliver_effect",
    "fold_effect_outbox + _load_delivery_ledger",
)
_register(
    "effect_receipt", "runtime", _S,
    "SingleRuntime._deliver_effect/resolve_effect",
    "fold_effect_outbox + _load_delivery_ledger",
)
_register(
    "input_received", "runtime", _S,
    "SingleRuntime._submit_effect",
    "_load_delivery_ledger（幂等）+ 事件窗口",
)
_register(
    "turn_ledger_snapshot", "runtime", _D,
    "RoleRuntime._write_terminal_snapshot/SingleRuntime._ensure_recovered",
    "initial_states_from_snapshots",
)
_register(
    "activation_decided", "runtime", _A,
    "RoleRuntime._record_admission", "Studio 提交启发式 + 事件窗口",
)
_register("step_prepared", "runtime", _A, "Turn.commit_step", "StudioRecorder.steps + 事件窗口")
_register(
    "step_partial", "runtime", _A,
    "Turn._commit_spoken_partial", "StudioRecorder.steps + 事件窗口",
)
_register(
    "effect_sent", "runtime", _A,
    "SingleRuntime._record_effect", "事件窗口 + trace_records",
)
_register("effect_result", "runtime", _A, "SingleRuntime._record_effect", "事件窗口")
_register("effect_dropped", "runtime", _A, "SingleRuntime._record_effect", "事件窗口")
_register("input_dropped", "runtime", _A, "SingleRuntime._drop_inbound", "事件窗口")
_register(
    "output_skipped", "runtime", _A,
    "OutputGateway._record", "Studio 输出重建 + 事件窗口",
)
_register("output_dispatched", "runtime", _A, "OutputGateway._record", "Studio 输出重建")
_register(
    "output_dispatch_failed", "runtime", _A,
    "OutputGateway._record", "Studio 输出重建 + 事件窗口",
)
_register("runtime_error", "runtime", _A, "Turn.execute", "事件窗口")

# -- outbound 域：动作意图/结果 ↔ runtime 动作 outbox ---------------------
_register(
    "action_intent", "outbound", _S,
    "ActionDispatcher._record_intent", "fold_action_outbox",
)
_register(
    "action_result", "outbound", _S,
    "ActionDispatcher._record_action/SingleRuntime.resolve_action",
    "fold_action_outbox + Studio 输出重建",
)

# -- agent 域：模型/工具交换审计（transcript 由历史条目重建）--------------
_register("model_request", "agent", _A, "run_agent_loop", "事件窗口 + trace_records")
_register("model_response", "agent", _A, "run_agent_loop", "事件窗口 + trace_records")
_register("model_error", "agent", _A, "run_agent_loop", "事件窗口")
_register("model_partial", "agent", _A, "run_agent_loop", "事件窗口")
_register("tool_call", "agent", _A, "run_agent_loop", "事件窗口")
_register("tool_result", "agent", _A, "run_agent_loop", "事件窗口")

# -- meeting 域：MeetingRecorder 编码 ↔ rebuild/unfinished_meetings -------
_register(
    "meeting_opened", "meeting", _S,
    "MeetingRecorder.record_opened", "rebuild + unfinished_meetings",
)
_register(
    "meeting_member", "meeting", _S,
    "MeetingRecorder.record_member", "rebuild",
)
_register("meeting_edge", "meeting", _S, "MeetingRecorder.record_edge", "rebuild")
_register("meeting_act", "meeting", _S, "MeetingRecorder.record_act", "rebuild")
_register(
    "meeting_finished", "meeting", _S,
    "MeetingRecorder.record_finished", "rebuild + unfinished_meetings",
)
_register(
    "meeting_recovered", "meeting", _S,
    "MeetingRecorder.record_recovered", "unfinished_meetings + rebuild",
)

# -- studio 域：StudioRecorder 编码 ↔ rebuild + FactLedger ----------------
_register(
    "submission_started", "studio", _S,
    "StudioRecorder.submission_started", "StudioRecorder.rebuild",
)
_register(
    "submission_completed", "studio", _S,
    "StudioRecorder.submission_completed", "StudioRecorder.rebuild",
)
_register(
    "studio_reveal", "studio", _S,
    "StudioRecorder.reveal", "StudioRecorder.rebuild + FactLedger.apply",
)
_register(
    "studio_change", "studio", _S,
    "StudioRecorder.change", "StudioRecorder.rebuild + snapshot",
)


def spec(kind: str) -> RecordKindSpec | None:
    """返回一个 kind 的配对声明；未登记返回 None。"""
    return RECORD_KINDS.get(kind)


def kinds_by_category(category: RecordCategory) -> frozenset[str]:
    """返回指定分类的全部 kind。"""
    return frozenset(
        kind for kind, item in RECORD_KINDS.items() if item.category is category
    )


STATE_KINDS = kinds_by_category(RecordCategory.STATE)
AUDIT_KINDS = kinds_by_category(RecordCategory.AUDIT)
DERIVED_KINDS = kinds_by_category(RecordCategory.DERIVED)

__all__ = [
    "RECORD_KINDS",
    "STATE_KINDS",
    "AUDIT_KINDS",
    "DERIVED_KINDS",
    "spec",
    "kinds_by_category",
]