"""Role 写侧实现：字段事务、快照与历史投影。

Role 仍是直属字段、公共入口与不变量的唯一所有者；本模块只承接这些操作的
实现，不持有状态、不引入新门面。所有函数都接收活 Role，公开方法只做薄委托。
"""

from __future__ import annotations

import copy
import logging
import time
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from .types import (
    ContextPolicy,
    HistoryEntry,
    RoleCard,
    RolePatch,
    RoleUpdate,
    RoleUpdateError,
    RoleWriter,
    ToolPolicy,
    _tuple_field,
)

if TYPE_CHECKING:
    from conversation.role.role import Role

_WRITABLE_FIELDS = frozenset({"card", "history", "configs"})


@dataclass(frozen=True)
class _RoleSnapshot:
    """一次写入前的角色现场，用于失败时整体回滚。

    事务内历史只追加、旧条目不被修改，因此历史只需记录长度，
    回滚时截断尾部即可，避免每次提交深拷贝整段历史。
    """

    card: RoleCard
    configs: dict[str, Any]
    history_len: int
    seq: int
    local_seq: int


def _validate_config_values(configs: dict[str, Any]) -> None:
    """校验已知配置键；未知键是开放配置，不解释也不拒绝。"""
    if not isinstance(configs, dict):
        raise RoleUpdateError("configs 必须是字典")
    try:
        context = configs.get("context", {})
        tool = configs.get("tool", {})
        if not isinstance(context, dict):
            raise TypeError("configs.context 必须是字典")
        if not isinstance(tool, dict):
            raise TypeError("configs.tool 必须是字典")
        ContextPolicy.from_dict(context)
        ToolPolicy.from_dict(tool)
    except (TypeError, ValueError) as exc:
        raise RoleUpdateError(f"角色配置非法: {exc}") from exc


def validate_configs(role: "Role") -> None:
    """校验角色当前的已知配置键。"""
    _validate_config_values(role._configs)


def apply_patch(
    role: "Role",
    patch: RolePatch,
    *,
    writer: RoleWriter = RoleWriter.HOST,
) -> RolePatch:
    """按写入来源校验边界，原子应用字段更新与历史追加并提交角色记录。

    `card` 支持 RoleCard 或直接字段映射；configs 按键合并，已知的 context/tool
    配置在提交前校验，未知键原样保存；`history` 只做追加。越界更新整体拒绝，
    不进行部分应用。角色状态先在本事务内修改，再由 RoleStore 一次提交记录，
    失败回滚全部状态。返回值仍是 RolePatch：已提交的历史以一条
    `RoleUpdate("history", 已提交历史)` 表示。
    """
    if not isinstance(writer, RoleWriter):
        raise RoleUpdateError("未知的角色写入来源")
    if not patch.updates:
        return RolePatch()

    for update in patch.updates:
        filtered = role._write_policy.filter_update(writer, update)
        if filtered is None or filtered != update:
            raise RoleUpdateError(
                f"写入来源 {writer.value} 无权修改字段: {update.field}"
            )

    previous = _capture_state(role)
    audit_updates: list[RoleUpdate] = []
    pending_history: list[HistoryEntry] = []
    state_changed = False
    _begin_write(role)
    try:
        for update in patch.updates:
            if update.field not in _WRITABLE_FIELDS:
                raise RoleUpdateError(f"未知角色字段: {update.field}")
            if update.field == "history":
                _append_update_history(role, update.value, pending_history)
                continue
            _apply_field_update(role, update)
            state_changed = True
            audit_updates.append(copy.deepcopy(update))

        if state_changed:
            validate_configs(role)

        committed: tuple[HistoryEntry, ...] = ()
        if audit_updates or pending_history:
            committed = role._role_store.save(
                role.id,
                card=role._card,
                configs=role._configs,
                updates=tuple(audit_updates),
                history=tuple(pending_history),
            )
            _commit_history_seqs(role, pending_history, committed)
            for entry in committed:
                role._seq = max(role._seq, entry.seq)
            committed = tuple(copy.deepcopy(committed))
    except Exception:
        _restore_state(role, previous)
        raise
    finally:
        _end_write(role)
    try:
        if role._role_store.checkpoint_due(role.id):
            role._role_store.checkpoint_if_due(
                role.id,
                card=role._card,
                configs=role._configs,
                history=role.history_snapshot(),
                last_seq=role.last_seq,
            )
    except Exception:
        logging.getLogger(__name__).exception(
            "角色检查点写入失败: %s", role.id
        )
    applied = list(audit_updates)
    if committed:
        applied.append(RoleUpdate("history", committed))
    return RolePatch(updates=tuple(applied))


def _capture_state(role: "Role") -> _RoleSnapshot:
    """复制当前直属状态，供写事务失败时恢复。"""
    return _RoleSnapshot(
        card=copy.deepcopy(role._card),
        configs=copy.deepcopy(role._configs),
        history_len=len(role._history),
        seq=role._seq,
        local_seq=role._local_seq,
    )


def _restore_state(role: "Role", state: _RoleSnapshot) -> None:
    """把角色直属状态恢复到写入前的现场。"""
    role._card = state.card
    role._configs = state.configs
    del role._history[state.history_len:]
    role._seq = state.seq
    role._local_seq = state.local_seq


def _apply_field_update(role: "Role", update: RoleUpdate) -> None:
    """把一条非历史字段更新写入当前角色。"""
    if update.field == "card":
        _merge_card(role, update.value)
        return
    if update.field == "configs":
        if not isinstance(update.value, dict):
            raise RoleUpdateError("configs 必须是字典")
        role._configs.update(copy.deepcopy(update.value))
        return
    raise RoleUpdateError(f"未知角色字段: {update.field}")


def _merge_card(role: "Role", value: Any) -> None:
    """把 RoleCard 或直接字段映射合并进当前卡。"""
    if isinstance(value, RoleCard):
        if value.id != role.id:
            raise RoleUpdateError("角色卡 id 不可变")
        role._card = copy.deepcopy(value)
        return
    if not isinstance(value, dict):
        raise RoleUpdateError("card 字段必须是 RoleCard 或字典")
    applied: dict[str, Any] = {}
    for key, item in value.items():
        if key not in RoleCard.CONTENT_FIELDS:
            raise RoleUpdateError(f"未知角色卡字段: {key}")
        applied[key] = (
            _tuple_field(item)
            if key in RoleCard.TUPLE_FIELDS
            else copy.deepcopy(item)
        )
    if applied:
        role._card = replace(role._card, **applied)


def _next_local_seq(role: "Role") -> int:
    """分配只在当前进程有效的负数历史序号。"""
    role._local_seq -= 1
    return role._local_seq


def _append_update_history(
    role: "Role",
    value: Any,
    pending: list[HistoryEntry],
) -> None:
    """把 history 字段更新解析为一条或多条追加。"""
    if isinstance(value, HistoryEntry):
        entries = (value,)
    elif isinstance(value, (list, tuple)):
        entries = tuple(value)
    else:
        raise RoleUpdateError("history 字段只接受 HistoryEntry 或列表")
    if not all(isinstance(entry, HistoryEntry) for entry in entries):
        raise RoleUpdateError("history 字段只能包含 HistoryEntry")
    for entry in entries:
        _append_history_entry(role, entry, pending)


def _append_history_entry(
    role: "Role",
    entry: HistoryEntry,
    pending: list[HistoryEntry],
) -> None:
    """在事务内追加一条历史并登记待提交条目。"""
    entry = replace(
        copy.deepcopy(entry),
        recorded_at=entry.recorded_at or time.time(),
        seq=_next_local_seq(role),
    )
    role._history.append(entry)
    pending.append(entry)


def _commit_history_seqs(
    role: "Role",
    pending: list[HistoryEntry],
    committed: tuple[HistoryEntry, ...],
) -> None:
    """把已提交历史条目的真实 store 序号写回活角色投影。

    待提交条目就是本事务追加的历史尾部，直接按下标替换，不扫描整段历史。
    """
    base = len(role._history) - len(pending)
    for offset, final in enumerate(committed):
        role._history[base + offset] = copy.deepcopy(final)


def _begin_write(role: "Role") -> None:
    """进入单角色写入临界区。"""
    if role._applying:
        raise RuntimeError(f"角色 {role.id} 正在提交修改，不能重入")
    role._applying = True


def _end_write(role: "Role") -> None:
    """退出单角色写入临界区。"""
    role._applying = False


def restore_history(
    role: "Role",
    entries: tuple[HistoryEntry, ...] | list[HistoryEntry],
    *,
    last_seq: int | None = None,
) -> tuple[HistoryEntry, ...]:
    """按记录重建历史投影；只允许抬高水位，不写 Store。

    这是重放/重建入口，不是外部历史修改命令。删除、裁剪与临时序号都只在
    当前投影中；重开角色会回到记录流定义的 canonical history。
    """
    if any(not isinstance(entry, HistoryEntry) for entry in entries):
        raise TypeError("history 只能包含 HistoryEntry")
    role._history = [copy.deepcopy(entry) for entry in entries]
    if last_seq is not None:
        role._seq = max(role._seq, int(last_seq))
    role._seq = max(
        role._seq,
        max((max(0, entry.seq) for entry in role._history), default=0),
    )
    return history_snapshot(role)


def history_snapshot(
    role: "Role", limit: int | None = None
) -> tuple[HistoryEntry, ...]:
    """返回与活角色独立的历史快照，并支持 limit。"""
    if limit is None:
        entries = tuple(role._history)
    elif limit <= 0:
        return ()
    else:
        entries = tuple(role._history[-limit:])
    return copy.deepcopy(entries)
