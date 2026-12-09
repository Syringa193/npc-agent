"""启动对账投影：把 turn_* 记录折叠为每角色的小账本。

投影是纯函数，消费共享记录流并返回可按角色查询的 `LedgerState`；快照只是
派生检查点，随时可由记录流重建。运行时不把查询语义放进 Store，本模块只认识
runtime 自己写的 turn_* kind。

`RecoveryCache` 是派生的启动加速器：记录上次对账的账本、幂等账本与用量合计
及对应水位，启动时只重放水位之后的记录；缓存缺失、损坏、水位超前或锚点指纹
不符时整体回退到全量重放，记录流始终是唯一权威。
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

from conversation.role.store.json_file import atomic_write_json, read_json
from conversation.role.types import Record
from conversation.types import (
    Activation,
    Effect,
    IncompleteAction,
    IncompleteEffect,
    IncompleteTurn,
    RecoveryAction,
)

TERMINAL_KINDS = frozenset({"turn_completed", "turn_aborted", "turn_recovered"})
TURN_LEDGER_SNAPSHOT = "turn_ledger_snapshot"
RECOVERY_CACHE_VERSION = 7

log = logging.getLogger(__name__)


# -- 账本与缓存类型 --------------------------------------------------------


@dataclass
class LedgerState:
    """单角色的对账账本：未终结 Turn、发票意图、最近终态与版本。"""

    role_id: str
    open_turn: dict[str, Any] | None = None
    admitted: dict[str, Any] | None = None
    pending: dict[str, Any] | None = None
    last_terminal: dict[str, Any] | None = None
    watermark_seq: int = 0


@dataclass
class RecoveryCache:
    """上次对账后的派生状态，只用于加速下一次启动。

    anchor 是水位记录的指纹；记录流被清空或重写后即使序号重新增长，
    指纹不匹配也会让缓存整体失效。
    """

    record_seq: int
    states: dict[str, LedgerState]
    delivery_ledger: dict[str, dict[str, Any]]
    usage_totals: dict[str, dict[str, Any]]
    action_intents: dict[str, dict[str, Any]]
    effect_intents: dict[str, dict[str, Any]]
    restart_intents: dict[str, dict[str, Any]]
    usage_turns: dict[str, dict[str, Any]] = field(default_factory=dict)
    anchor: dict[str, str] | None = None


# -- 启动缓存 --------------------------------------------------------------


def record_fingerprint(record: Record | None) -> dict[str, str] | None:
    """返回一条记录的种类与内容指纹；空记录返回 None。"""
    if record is None:
        return None
    payload = json.dumps(
        {"kind": record.kind, "data": record.data},
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return {
        "kind": record.kind,
        "digest": hashlib.sha1(payload.encode("utf-8")).hexdigest(),
    }


def load_recovery_cache(path: str | Path) -> RecoveryCache | None:
    """读取启动缓存；缺失、损坏或形状不符时返回 None（回退全量重放）。"""
    try:
        data = read_json(path)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("version") != RECOVERY_CACHE_VERSION:
        return None
    record_seq = data.get("record_seq")
    if (
        isinstance(record_seq, bool)
        or not isinstance(record_seq, int)
        or record_seq < 0
    ):
        return None
    raw_states = data.get("states")
    if not isinstance(raw_states, dict):
        return None
    states: dict[str, LedgerState] = {}
    for role_id, raw in raw_states.items():
        if not isinstance(role_id, str) or not role_id:
            return None
        if not isinstance(raw, dict):
            return None
        state = LedgerState(role_id)
        if not _load_state(state, raw):
            return None
        states[role_id] = state
    delivery = _dict_of_dicts(data.get("delivery_ledger"))
    usage = _dict_of_dicts(data.get("usage_totals"))
    intents = _dict_of_dicts(data.get("action_intents"))
    effect_intents = _dict_of_dicts(data.get("effect_intents"))
    restarts = _dict_of_dicts(data.get("restart_intents"))
    usage_turns = _dict_of_dicts(data.get("usage_turns"))
    if (
        delivery is None
        or usage is None
        or intents is None
        or effect_intents is None
        or restarts is None
        or usage_turns is None
    ):
        return None
    anchor = data.get("anchor")
    if anchor is not None:
        if (
            not isinstance(anchor, dict)
            or not isinstance(anchor.get("kind"), str)
            or not isinstance(anchor.get("digest"), str)
        ):
            return None
        anchor = {"kind": anchor["kind"], "digest": anchor["digest"]}
    if record_seq > 0 and anchor is None:
        return None
    return RecoveryCache(
        record_seq,
        states,
        delivery,
        usage,
        intents,
        effect_intents,
        restarts,
        usage_turns,
        anchor,
    )


def save_recovery_cache(path: str | Path, cache: RecoveryCache) -> None:
    """原子写入启动缓存；记录流仍是唯一权威。"""
    atomic_write_json(
        path,
        {
            "version": RECOVERY_CACHE_VERSION,
            "record_seq": int(cache.record_seq),
            "states": {
                role_id: asdict(state)
                for role_id, state in cache.states.items()
            },
            "delivery_ledger": copy.deepcopy(cache.delivery_ledger),
            "usage_totals": copy.deepcopy(cache.usage_totals),
            "usage_turns": copy.deepcopy(cache.usage_turns),
            "action_intents": copy.deepcopy(cache.action_intents),
            "effect_intents": copy.deepcopy(cache.effect_intents),
            "restart_intents": copy.deepcopy(cache.restart_intents),
            "anchor": copy.deepcopy(cache.anchor),
        },
        compact=True,
    )


def settle_recovered_states(
    states: dict[str, LedgerState], *, watermark_seq: int
) -> dict[str, LedgerState]:
    """把对账后的账本推进到已结算边界，供缓存快进使用。

    与快照初始化语义一致：已报告过的未终结工作不再重复报告，
    待处理激活也不跨过对账边界。
    """
    settled = copy.deepcopy(states)
    for state in settled.values():
        state.open_turn = None
        state.admitted = None
        state.pending = None
        state.watermark_seq = max(state.watermark_seq, watermark_seq)
    return settled


# -- 记录折叠 --------------------------------------------------------------


def fold_action_outbox(
    records: Iterable[Record],
    *,
    initial: dict[str, dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """折叠 action_intent/action_result，返回仍未落地的动作意图。"""
    intents = {
        action_id: dict(data)
        for action_id, data in (initial or {}).items()
    }
    for record in records:
        data = record.data
        if not isinstance(data, dict):
            continue
        action_id = data.get("action_id")
        if not isinstance(action_id, str) or not action_id:
            continue
        if record.kind == "action_intent":
            intents[action_id] = dict(data)
        elif record.kind == "action_result":
            intents.pop(action_id, None)
    return intents


def fold_effect_outbox(
    records: Iterable[Record],
    *,
    initial: dict[str, dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """折叠 effect_intent/effect_receipt，返回没有回执的效果意图。"""
    intents = {
        key: dict(data) for key, data in (initial or {}).items()
    }
    for record in records:
        data = record.data
        if not isinstance(data, dict):
            continue
        key = data.get("idempotency_key")
        if not isinstance(key, str) or not key:
            continue
        if record.kind == "effect_intent":
            intents[key] = dict(data)
        elif record.kind == "effect_receipt":
            intents.pop(key, None)
    return intents


def fold_restart_intents(
    records: Iterable[Record],
    *,
    initial: dict[str, dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """折叠重开意图与已消费的重开票，返回仍需重开的角色意图。

    `turn_recovered(repair_and_restart)` 会登记意图；随后以该意图的
    `turn_id` 为 `origin_turn_id` 的票或回合启动记录表示意图已消费。
    """
    intents = {
        role_id: dict(data) for role_id, data in (initial or {}).items()
    }
    for record in records:
        data = record.data
        if not isinstance(data, dict):
            continue
        role_id = data.get("role_id")
        if not isinstance(role_id, str) or not role_id:
            continue
        if record.kind == "turn_recovered":
            if (
                data.get("action") == RecoveryAction.REPAIR_AND_RESTART.value
                and isinstance(data.get("trigger"), dict)
            ):
                trigger_data = data["trigger"]
                intents[role_id] = {
                    "role_id": role_id,
                    "turn_id": str(data.get("turn_id", "")),
                    "trigger": dict(trigger_data),
                    "observation_seq": _non_negative_int(
                        data.get("observation_seq")
                    ),
                    "required": _required(data),
                    "restart_attempts": _non_negative_int(
                        data.get("restart_attempts")
                    ),
                }
        elif record.kind in {"turn_ticket", "turn_started"}:
            intent = intents.get(role_id)
            if intent is None:
                continue
            meta = data.get("meta")
            origin = data.get("origin_turn_id") or (
                meta.get("origin_turn_id") if isinstance(meta, dict) else ""
            )
            if origin == intent.get("turn_id"):
                intents.pop(role_id, None)
    return intents


def latest_snapshots(records: Iterable[Record]) -> dict[str, Record]:
    """返回每角色最新的一条 turn_ledger_snapshot。"""
    latest: dict[str, Record] = {}
    for record in records:
        if record.kind != TURN_LEDGER_SNAPSHOT:
            continue
        data = record.data
        if not isinstance(data, dict):
            continue
        role_id = data.get("role_id")
        if not isinstance(role_id, str) or not role_id:
            continue
        current = latest.get(role_id)
        if current is None or record.seq > current.seq:
            latest[role_id] = record
    return latest


def initial_states_from_snapshots(
    records: Iterable[Record],
) -> tuple[dict[str, LedgerState], int]:
    """用每角色最新检查点初始化账本，返回 (states, 最早检查点水位)。"""
    snapshots = latest_snapshots(records)
    states: dict[str, LedgerState] = {}
    start_seq = 0
    for role_id, record in snapshots.items():
        state = LedgerState(role_id)
        data = record.data
        if isinstance(data, dict):
            _apply_snapshot(state, data)
        state.watermark_seq = record.seq
        states[role_id] = state
        start_seq = record.seq if start_seq == 0 else min(start_seq, record.seq)
    return states, start_seq


def project_turn_ledger(
    records: Iterable[Record],
    *,
    initial: dict[str, LedgerState] | None = None,
) -> dict[str, LedgerState]:
    """按顺序折叠 turn_* 记录，返回每角色账本。"""
    states: dict[str, LedgerState] = copy.deepcopy(initial or {})

    def state_for(role_id: str) -> LedgerState:
        """取或创建角色账本状态。"""
        state = states.get(role_id)
        if state is None:
            state = LedgerState(role_id)
            states[role_id] = state
        return state

    for record in records:
        data = record.data
        if not isinstance(data, dict):
            continue
        role_id = data.get("role_id")
        if not isinstance(role_id, str) or not role_id:
            continue
        state = state_for(role_id)
        state.watermark_seq = max(state.watermark_seq, record.seq)
        if record.kind == TURN_LEDGER_SNAPSHOT:
            _apply_snapshot(state, data)
        elif record.kind == "turn_ticket":
            state.admitted = dict(data)
            state.pending = None
        elif record.kind == "activation_pending":
            state.pending = dict(data)
        elif record.kind == "activation_pending_cleared":
            state.pending = None
        elif record.kind == "ticket_canceled":
            if (
                state.admitted is not None
                and state.admitted.get("ticket_id") == data.get("ticket_id")
            ):
                state.admitted = None
        elif record.kind == "turn_started":
            state.open_turn = dict(data)
            state.open_turn.setdefault("steps_committed", 0)
            state.admitted = None
        elif record.kind == "role_patch_committed":
            if (
                state.open_turn is not None
                and state.open_turn.get("turn_id") == data.get("turn_id")
            ):
                state.open_turn["committed"] = True
                state.open_turn["phase"] = "committing"
                step = data.get("step", 0)
                step = step if isinstance(step, int) and not isinstance(
                    step, bool
                ) else 0
                state.open_turn["steps_committed"] = max(
                    state.open_turn.get("steps_committed", 0), step + 1
                )
        elif record.kind in TERMINAL_KINDS:
            state.last_terminal = {
                "turn_id": data.get("turn_id"),
                "kind": record.kind,
                "seq": record.seq,
                "data": dict(data),
            }
            if (
                state.open_turn is not None
                and state.open_turn.get("turn_id") == data.get("turn_id")
            ):
                state.open_turn = None
            if (
                state.admitted is not None
                and state.admitted.get("turn_id") == data.get("turn_id")
            ):
                state.admitted = None
    return states


def _apply_snapshot(state: LedgerState, data: dict[str, Any]) -> None:
    """用检查点重置可折叠状态；检查点不包含未终结 Turn 时清空它们。

    终态检查点可能携带未结算 pending（终态记录先于 settle 释放写入），
    有则恢复，没有则保持清空。
    """
    state.last_terminal = (
        dict(data["last_terminal"])
        if isinstance(data.get("last_terminal"), dict)
        else None
    )
    state.open_turn = None
    state.admitted = None
    pending = data.get("pending")
    state.pending = dict(pending) if isinstance(pending, dict) else None


# -- Effect 编解码 ---------------------------------------------------------


def effect_payload(effect: Effect) -> dict[str, Any]:
    """把 Effect 编码为记录中可持久化、可重建的完整载荷。"""
    return {
        "source_id": effect.source_id,
        "target_id": effect.target_id,
        "kind": effect.kind,
        "data": copy.deepcopy(effect.data),
        "message_role": effect.message_role,
        "activation": effect.activation.value,
        "preempt": effect.preempt,
        "reason": effect.reason,
        "meta": copy.deepcopy(effect.meta),
        "idempotency_key": effect.idempotency_key,
    }


def effect_from_data(data: Any) -> Effect | None:
    """从记录中的 JSON 投影重建 Effect；非法数据返回 None。

    记录直接带 activation/preempt；缺失字段按默认值处理。重启时没有活跃
    Turn，preempt 只作为审计事实保留。
    """
    if not isinstance(data, dict):
        return None
    try:
        activation, preempt = _decode_activation(data)
        return Effect(
            source_id=str(data.get("source_id", "")),
            target_id=str(data.get("target_id", "")),
            kind=str(data.get("kind", "")),
            data=dict(data.get("data") or {}),
            message_role=str(data.get("message_role", "system")),
            activation=activation,
            preempt=preempt,
            reason=str(data.get("reason", "")),
            meta=dict(data.get("meta") or {}),
            idempotency_key=str(data.get("idempotency_key", "")),
        )
    except (TypeError, ValueError):
        return None


def restart_turn_from_intent(
    data: dict[str, Any],
) -> IncompleteTurn | None:
    """把持久化的重开意图还原为可再次发票的未完成回合。"""
    trigger = effect_from_data(data.get("trigger"))
    role_id = data.get("role_id")
    if trigger is None or not isinstance(role_id, str) or not role_id:
        return None
    attempts = _non_negative_int(data.get("restart_attempts"))
    meta = dict(data.get("meta") or {})
    if attempts:
        meta["restart_attempts"] = attempts
    return IncompleteTurn(
        role_id=role_id,
        turn_id=str(data.get("turn_id", "")),
        status="started_precommit",
        trigger=trigger,
        observation_seq=_non_negative_int(data.get("observation_seq")),
        required=_required(data),
        restart_attempts=attempts,
        ticket_meta=meta,
    )


# -- 对账报告 --------------------------------------------------------------


def incomplete_turns(
    states: dict[str, LedgerState],
) -> list[IncompleteTurn]:
    """把账本里的未终结工作转换为对账报告条目。"""
    turns: list[IncompleteTurn] = []
    for state in states.values():
        if state.open_turn is not None:
            data = state.open_turn
            trigger = effect_from_data(data.get("trigger"))
            committed = bool(data.get("committed"))
            turns.append(
                IncompleteTurn(
                    role_id=state.role_id,
                    turn_id=str(data.get("turn_id", "")),
                    status=(
                        "started_postcommit"
                        if committed
                        else "started_precommit"
                    ),
                    trigger=trigger,
                    observation_seq=_non_negative_int(
                        data.get("observation_seq")
                    ),
                    required=_required(data),
                    committed=committed,
                    steps_committed=_non_negative_int(
                        data.get("steps_committed")
                    ),
                    restart_attempts=_restart_attempts(data.get("meta")),
                    ticket_meta=dict(data.get("meta") or {}),
                )
            )
        elif state.admitted is not None:
            data = state.admitted
            turns.append(
                IncompleteTurn(
                    role_id=state.role_id,
                    turn_id=str(data.get("turn_id", "")),
                    status="admitted",
                    trigger=effect_from_data(data.get("trigger")),
                    observation_seq=_non_negative_int(
                        data.get("observation_seq")
                    ),
                    required=_required(data),
                    restart_attempts=_restart_attempts(data.get("meta")),
                    ticket_meta=dict(data.get("meta") or {}),
                )
            )
        pending = state.pending
        if pending is not None:
            # 必跑 pending 即使被悬空回合/排队票抑制也要报告：重开原触发
            # 不会自动恢复它，丢失即违反"必跑 pending 必须跑"。可选意图
            # 是软触发，仍只在空闲形状下报告。
            idle_shape = state.admitted is None and (
                state.open_turn is None
                or bool(state.open_turn.get("committed"))
            )
            if idle_shape or bool(pending.get("required")):
                observation_seq = _non_negative_int(
                    pending.get("observation_seq")
                )
                turns.append(
                    IncompleteTurn(
                        role_id=state.role_id,
                        turn_id=(
                            f"{state.role_id}:pending:{observation_seq}"
                        ),
                        status="pending",
                        trigger=effect_from_data(pending.get("trigger")),
                        observation_seq=observation_seq,
                        required=_required(pending),
                        ticket_meta=dict(pending.get("meta") or {}),
                    )
                )
    turns.sort(key=lambda turn: (turn.role_id, turn.turn_id))
    return turns


def detect_committed_steps(
    records: Iterable[Record], *, role_id: str, turn_id: str
) -> int:
    """从已落盘历史条目检测某回合实际提交到的 step 数。

    两段落盘窗口下角色历史可能先于 role_patch_committed 标记持久化；
    msg_append 条目带 turn_id/step 戳，据此把幻影提交识别为已提交，避免
    重启重放产生重复台词。纯卡更新没有历史戳，不在检测范围（危害低）。
    """
    steps = 0
    for record in records:
        if record.kind != "msg_append":
            continue
        data = record.data
        if not isinstance(data, dict) or data.get("role_id") != role_id:
            continue
        entry = data.get("entry")
        if not isinstance(entry, dict) or entry.get("turn_id") != turn_id:
            continue
        step = entry.get("step", 0)
        if isinstance(step, int) and not isinstance(step, bool):
            steps = max(steps, step + 1)
    return steps


def outbox_actions(
    intents: dict[str, dict[str, Any]],
) -> list[IncompleteAction]:
    """把未落地动作意图映射转换为对账报告条目。"""
    return [
        IncompleteAction(
            role_id=str(data.get("role_id", "")),
            turn_id=str(data.get("turn_id", "")),
            action_id=action_id,
            action_type=str(data.get("action_type", "")),
            action=dict(data.get("action") or {}),
        )
        for action_id, data in intents.items()
    ]


def outbox_effects(
    intents: dict[str, dict[str, Any]],
) -> list[IncompleteEffect]:
    """把未落地效果意图映射转换为对账报告条目。"""
    return [
        IncompleteEffect(
            idempotency_key=key,
            target_id=str(data.get("role_id", "")),
            source_id=str(data.get("source_id", "")),
            kind=str(data.get("kind", "")),
            turn_id=str(data.get("turn_id", "")),
            effect=effect_from_data(data.get("effect")),
        )
        for key, data in sorted(intents.items())
    ]


def ledger_snapshot_data(state: LedgerState) -> dict[str, Any]:
    """构造一条 turn_ledger_snapshot 的派生数据。"""
    return {
        "role_id": state.role_id,
        "watermark_seq": state.watermark_seq,
        "last_terminal": (
            dict(state.last_terminal)
            if state.last_terminal is not None
            else None
        ),
    }


# -- 私有解析 --------------------------------------------------------------


def _load_state(state: LedgerState, raw: dict[str, Any]) -> bool:
    """从缓存数据恢复单角色账本；形状错误返回 False。"""
    for name in ("open_turn", "admitted", "pending", "last_terminal"):
        value = raw.get(name)
        if value is not None and not isinstance(value, dict):
            return False
        setattr(state, name, copy.deepcopy(value))
    for name in ("watermark_seq",):
        value = raw.get(name, 0)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return False
        setattr(state, name, value)
    return True


def _dict_of_dicts(value: Any) -> dict[str, dict[str, Any]] | None:
    """校验字符串键到对象映射；非法返回 None。"""
    if not isinstance(value, dict):
        return None
    result: dict[str, dict[str, Any]] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not key or not isinstance(item, dict):
            return None
        result[key] = copy.deepcopy(item)
    return result


def _non_negative_int(value: Any) -> int:
    """读取非负整数；布尔与非法值按 0。"""
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(0, value)


def _decode_activation(data: dict[str, Any]) -> tuple[Activation, bool]:
    """读取激活三态与抢占标记；缺失或非法值按默认值处理。"""
    raw = data.get("activation", Activation.NEVER.value)
    try:
        activation = raw if isinstance(raw, Activation) else Activation(raw)
    except (TypeError, ValueError):
        activation = Activation.NEVER
    return activation, data.get("preempt") is True


def _required(data: dict[str, Any]) -> bool:
    """读取必跑标记；缺失或非布尔值按 False。"""
    return data.get("required") is True


def _restart_attempts(meta: Any) -> int:
    """读取重开票 meta 中已经消费过的重开次数。"""
    if not isinstance(meta, dict):
        return 0
    return _non_negative_int(meta.get("restart_attempts"))


__all__ = [
    "LedgerState",
    "RECOVERY_CACHE_VERSION",
    "RecoveryCache",
    "TURN_LEDGER_SNAPSHOT",
    "TERMINAL_KINDS",
    "detect_committed_steps",
    "effect_from_data",
    "effect_payload",
    "fold_action_outbox",
    "fold_effect_outbox",
    "fold_restart_intents",
    "incomplete_turns",
    "initial_states_from_snapshots",
    "latest_snapshots",
    "ledger_snapshot_data",
    "load_recovery_cache",
    "outbox_actions",
    "outbox_effects",
    "project_turn_ledger",
    "record_fingerprint",
    "restart_turn_from_intent",
    "save_recovery_cache",
    "settle_recovered_states",
]
