"""Studio 独立运行时：装配现有框架并增加项目编辑、追踪与回放。

Studio 不修改对话核心；它拥有 GameSession、provider、事件订阅和角色存储，负责
把项目配置映射为框架装配，并把运行事实转换为 UI 可消费的快照。所有写操作共用
一把 mutation 锁，避免 HTTP 并发请求在会话重建与提交之间交错。
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import shutil
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Awaitable, Callable

from conversation.role.store.record_store import (
    MemoryRecordStore,
    SqliteRecordStore,
)
from conversation.role.types import Record, to_jsonable
from conversation.types import Activation
from pipeline import GameSession, InteractionResult
from studio.assembly import build_assembly
from studio.game import StudioAdapter
from studio.ledger import FactLedger
from studio.profiles import ProfileDefinition, get_profile, profile_catalog
from studio.project import (
    SCRIPT_VERBS,
    ScriptStep,
    StudioProject,
    load_project,
    parse_activation,
    parse_script_step,
    save_project,
)
from studio.records import StudioRecorder, SubmissionRecord
from studio.redaction import Redactor

_OUTPUT_WINDOW = 200
_SUBMISSION_WINDOW = 50
_CONTENT_FIELDS = ("name", "persona", "goals", "data")
_CONFIG_FIELDS = {
    "context": "context",
    "tools": "tool",
    "plugin_config": "plugin",
}
_DICT_FIELDS = ("data", "context", "tools", "plugin_config")
_SCENE_HISTORY = {
    "event_kind": "world_event",
    "modality": "system",
    "relation": "observer",
    "identified": True,
    "source_kind": "game",
    "trust": "game",
}


def _check_index(value: int, length: int, label: str) -> None:
    """校验列表序号；布尔值不算整数。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label}必须是整数")
    if value < 0 or value >= length:
        raise ValueError(f"{label}越界: {value}")


def _records_from_export(raw: Any) -> list[Record]:
    """把导出文件中的按角色分组记录还原为按序号排序的记录列表。"""
    if raw is None:
        return []
    if not isinstance(raw, dict):
        raise ValueError("state.records 必须是对象")
    records: list[Record] = []
    for items in raw.values():
        if not isinstance(items, list):
            raise ValueError("state.records 的每个角色值必须是数组")
        for item in items:
            if not isinstance(item, dict):
                raise ValueError("state.records 的条目必须是对象")
            seq = item.get("seq")
            kind = item.get("kind")
            data = item.get("data")
            if isinstance(seq, bool) or not isinstance(seq, int) or seq <= 0:
                raise ValueError("导入记录的 seq 必须是正整数")
            if not isinstance(kind, str) or not kind:
                raise ValueError("导入记录的 kind 必须是非空字符串")
            if not isinstance(data, dict):
                raise ValueError("导入记录的 data 必须是对象")
            records.append(
                Record(seq=seq, kind=kind, data=copy.deepcopy(data))
            )
    records.sort(key=lambda record: record.seq)
    if len({record.seq for record in records}) != len(records):
        raise ValueError("导入记录包含重复 seq")
    return records


@dataclass(frozen=True)
class _SnapshotProjection:
    """按记录水位与项目对象缓存的事件/步骤/脱敏投影。"""

    record_seq: int
    project: StudioProject
    redactor: Redactor
    events: list[dict[str, Any]]
    events_total: int
    steps: list[dict[str, Any]]
    steps_total: int


class StudioRuntime:
    """在现有框架之上提供项目编辑、模拟运行与观测快照。

    StudioRuntime 拥有 GameSession、provider、事件订阅和角色存储；切换配置时保留
    世界状态与历史，重置时清空运行痕迹。它只组合框架能力，不修改核心不变量。
    """

    def __init__(
        self,
        project: StudioProject,
        *,
        project_path: str | Path | None = None,
        save_dir: str | Path | None = None,
    ) -> None:
        """绑定项目与可选持久化位置，尚未启动会话。"""
        self._initial_project = project
        self._project = project
        self._profile: ProfileDefinition = get_profile(project.profile)
        self._save_dir = Path(save_dir) if save_dir is not None else None
        self._store = (
            SqliteRecordStore(self._save_dir / "records.sqlite3")
            if self._save_dir is not None
            else MemoryRecordStore()
        )
        self._recorder = StudioRecorder(self._store)
        self._ledger = FactLedger.from_project(project)
        self._dirty = False
        self._lock = asyncio.Lock()
        self._project_path = Path(project_path) if project_path is not None else None
        self._session: GameSession | None = None
        self._adapter: StudioAdapter | None = None
        self._provider: Any = None
        self._skills: Any = None
        self._snapshot_projection: _SnapshotProjection | None = None
        self._replay()

    @property
    def project(self) -> StudioProject:
        """返回当前项目定义。"""
        return self._project

    @property
    def provider(self) -> Any:
        """返回当前 provider，供离线测试检查请求。"""
        return self._provider

    @property
    def running(self) -> bool:
        """表示底层会话是否已启动。"""
        return self._session is not None

    def _replay(self) -> None:
        """从记录重放提交摘要、事实揭示与字段变化。"""
        role_ids = set(self._project.role_map())
        reveals, _ = self._recorder.rebuild()
        for fact_id, holders in reveals:
            self._ledger.apply(
                fact_id, (holder for holder in holders if holder in role_ids)
            )

    async def start(self) -> None:
        """装配并打开项目中的全部角色。"""
        async with self._lock:
            if self._session is None:
                await self._start_unlocked()

    async def stop(self) -> None:
        """停止当前会话并释放运行时句柄；停止失败也回到停止态。"""
        async with self._lock:
            await self._stop_unlocked()

    async def close(self) -> None:
        """停止会话并关闭自有记录存储；关闭后运行时不可再启动。"""
        async with self._lock:
            await self._stop_unlocked()
            close = getattr(self._store, "close", None)
            if callable(close):
                close()

    async def _start_unlocked(
        self, previous_state: dict[str, Any] | None = None
    ) -> None:
        """创建并启动会话；调用方必须持有 mutation 锁。"""
        assembly = await build_assembly(
            self._project,
            self._profile,
            self._ledger,
            self._store,
            previous_state=previous_state,
            recovery_cache_path=(
                self._save_dir / "recovery-cache.json"
                if self._save_dir is not None
                else None
            ),
            base_dir=(
                self._project_path.parent
                if self._project_path is not None
                else None
            ),
        )
        self._adapter = assembly.adapter
        self._provider = assembly.provider
        self._session = assembly.session
        self._skills = assembly.skills

    async def _stop_unlocked(self) -> None:
        """停止当前会话并先关闭可选技能插件；调用方必须持有 mutation 锁。"""
        session = self._session
        skills = self._skills
        self._skills = None
        if session is None:
            if skills is not None:
                skills.close()
            return
        try:
            if skills is not None:
                skills.close()
        finally:
            try:
                await session.stop()
            finally:
                self._session = None

    async def reset(self) -> None:
        """恢复初始世界与知识状态，并清空追踪和输出。"""
        async with self._lock:
            await self._stop_unlocked()
            self._store.clear()
            self._clear_derived_files()
            self._recorder.reset()
            self._ledger = FactLedger.from_project(self._project)
            self._project = replace(
                self._project,
                state=copy.deepcopy(self._initial_project.state),
                role_views=copy.deepcopy(self._initial_project.role_views),
            )
            self._adapter = None
            self._provider = None
            await self._start_unlocked()

    def _clear_derived_files(self) -> None:
        """删除检查点与启动缓存；记录流清空后它们不能再参与重放。"""
        if self._save_dir is None:
            return
        shutil.rmtree(self._save_dir / "role-checkpoints", ignore_errors=True)
        try:
            (self._save_dir / "recovery-cache.json").unlink()
        except OSError:
            pass

    async def set_profile(self, profile: str) -> None:
        """切换策略模板并保留当前世界、历史与输出。"""
        selected = get_profile(profile)
        async with self._lock:
            await self._stop_unlocked()
            previous = (
                self._adapter.export_state()
                if self._adapter is not None
                else None
            )
            self._profile = selected
            self._project = replace(self._project, profile=selected.name)
            self._dirty = True
            await self._start_unlocked(previous_state=previous)

    async def submit(
        self,
        audience: str,
        text: str,
        *,
        verb: str = "receive",
        speaker: str = "",
        targets: tuple[str, ...] = (),
        note: str = "",
        message_role: str = "user",
        source_id: str = "player",
        activation: Activation | str | None = None,
        interrupt: bool = False,
        whisper: bool = False,
        audience_roles: tuple[str, ...] = (),
        max_depth: int | None = None,
        speech_activation: Activation | str = Activation.AUTO,
        reveals: tuple[str, ...] = (),
        wait: bool = True,
    ) -> dict[str, Any]:
        """向一个或全部角色提交一次高层输入，并返回本次事件切片。

        首个位置参数沿用“输入目标”语义；回应受众、匿名、抢占与传播控制
        通过关键字传入，字段名与 GameSession 高层动词保持一致。未显式提供
        activation 时使用动词语义默认值（receive=auto、announce/say=never）。
        """
        async with self._lock:
            data: dict[str, Any] = {
                "verb": verb,
                "target": audience,
                "text": text,
                "speaker": speaker,
                "targets": list(targets),
                "audience": list(audience_roles),
                "note": note,
                "message_role": message_role,
                "source_id": source_id,
                "interrupt": interrupt,
                "whisper": whisper,
                "reveals": list(reveals),
            }
            if (
                verb in {"receive", "announce", "say"}
                and activation is not None
            ):
                data["activation"] = (
                    activation.value
                    if isinstance(activation, Activation)
                    else activation
                )
            if verb != "tell":
                data["max_depth"] = max_depth
                data["speech_activation"] = (
                    speech_activation.value
                    if isinstance(speech_activation, Activation)
                    else speech_activation
                )
            step = parse_script_step(data)
            self._validate_step(step)
            return await self._run_step(step, wait=wait)

    @staticmethod
    def _result_payload(result: Any) -> dict[str, Any] | None:
        """把高层回执或 TurnResult 投影为 JSON 字典。"""
        if result is None:
            return None
        if isinstance(result, InteractionResult):
            return to_jsonable(
                {
                    "role_id": result.role_id,
                    "delivered": result.delivered,
                    "reason": result.reason,
                    "replied": result.replied,
                    "say": result.say,
                    "changes": result.changes,
                    "turn": (
                        StudioRuntime._turn_payload(result.turn)
                        if result.turn is not None
                        else None
                    ),
                }
            )
        return StudioRuntime._turn_payload(result)

    @staticmethod
    def _turn_payload(result: Any) -> dict[str, Any]:
        """把内存 TurnResult 投影为包含派生视图的 JSON 字典。"""
        return to_jsonable(
            {
                "role_id": result.role_id,
                "turn_id": result.turn_id,
                "turn_seq": result.turn_seq,
                "response": result.response,
                "executed": result.executed,
                "blocks": result.blocks,
                "spoke": result.spoke,
                "metrics": result.metrics,
                "effects": result.effects,
                "knowledge_upto": result.knowledge_upto,
                "step_index": result.step_index,
                "steps": [
                    StudioRuntime._step_payload(step)
                    for step in result.steps
                ],
            }
        )

    @staticmethod
    def _step_payload(step: Any) -> dict[str, Any]:
        """投影一个 StepResult，并补齐不是 dataclass 字段的派生视图。"""
        payload = to_jsonable(step)
        payload["spoke"] = bool(step.spoke)
        return payload

    @staticmethod
    def _submission_status(
        events: list[dict[str, Any]], results: list[Any]
    ) -> str:
        """从事件与结果派生便于 UI 理解的提交状态。

        只有明确的激活拒绝才算 rejected；已激活但中止的回合不能被误标。
        """
        names = {event["name"] for event in events}
        if "turn_completed" in names:
            return "completed"
        for event in events:
            if event["name"] != "activation_decided":
                continue
            data = event.get("data")
            if isinstance(data, dict) and data.get("activated") is False:
                return "rejected"
        if names & {
            "input_dropped",
            "inbound_event_dropped",
            "effect_dropped",
        }:
            return "dropped"
        if "msg_append" in names:
            return "recorded"
        return "submitted"

    def _targets(self, audience: str) -> tuple[str, ...]:
        """把 all 或单个角色 id 解析为目标元组。"""
        role_ids = self._project.role_map()
        if audience == "all":
            return tuple(role_ids)
        if audience not in role_ids:
            raise ValueError(f"受众不存在: {audience}")
        return (audience,)

    def _validate_step(self, step: ScriptStep) -> None:
        """校验手动输入与脚本步骤引用的角色、事实与模板能力。"""
        role_ids = set(self._project.role_map())
        if step.target not in {"all", *role_ids}:
            raise ValueError(f"目标不存在: {step.target}")
        if step.verb in {"tell", "notify", "ask", "speak"} and step.target == "all":
            raise ValueError(f"动词 {step.verb} 需要具体的目标角色")
        for role_id in (*step.targets, *step.audience):
            if role_id not in role_ids:
                raise ValueError(f"受众不存在: {role_id}")
        if step.speaker and step.speaker not in role_ids:
            raise ValueError(f"说话者不存在: {step.speaker}")
        known_facts = self._project.fact_map()
        unknown = [fact_id for fact_id in step.reveals if fact_id not in known_facts]
        if unknown:
            raise ValueError(f"事实不存在: {', '.join(sorted(set(unknown)))}")
        if step.verb == "say" and self._profile.speech_only:
            raise ValueError("当前策略模板未安装传播组件，不能使用 say")

    @staticmethod
    def _step_label(step: ScriptStep) -> str:
        """生成 UI 与提交摘要使用的动词标签。"""
        if step.verb == "say":
            targets = "、".join(step.targets) or "全场"
            return f"say {step.speaker or '旁白'} → {targets}"
        if step.verb == "announce":
            return f"announce → {step.target}"
        return f"{step.verb} → {step.target}"

    async def _run_step(
        self, step: ScriptStep, *, wait: bool = True
    ) -> dict[str, Any]:
        """执行一条高层步骤并捕获提交摘要、事件与角色变化。"""
        return await self._capture(
            label=self._step_label(step),
            text=step.note if step.verb == "speak" else step.text,
            reveals=step.reveals,
            invoke=lambda: self._invoke(step, wait=wait),
            wait=wait,
        )

    async def _capture(
        self,
        *,
        label: str,
        text: str,
        reveals: tuple[str, ...],
        invoke: Callable[[], Awaitable[tuple[InteractionResult, ...]]],
        wait: bool = True,
    ) -> dict[str, Any]:
        """围绕一次高层调用记录提交摘要、事件、输出与角色变化。"""
        if self._session is None:
            raise RuntimeError("Studio 会话尚未启动")
        start_sequence = self._recorder.latest_seq()
        for fact_id in reveals:
            added = self._ledger.reveal(fact_id)
            if added:
                self._recorder.reveal(fact_id, added)
        submission_id = uuid.uuid4().hex
        created_at = time.time()
        self._recorder.submission_started(
            submission_id, label, text, created_at
        )
        output_start = len(self._adapter.outputs) if self._adapter else 0
        results = await invoke()
        if wait:
            await self._session.wait_idle()
        for result in results:
            for change in result.changes:
                self._recorder.change(
                    result.role_id,
                    change.field,
                    change.value,
                    change.accepted,
                    change.reason,
                    created_at,
                )
        records = self._store.read()
        observed, observed_total = self._recorder.events(
            start_sequence, records=records
        )
        status = self._submission_status(observed, list(results))
        output_count = (
            len(self._adapter.outputs) - output_start if self._adapter else 0
        )
        record = SubmissionRecord(
            id=submission_id,
            audience=label,
            text=text,
            status=status,
            result_count=sum(result.delivered for result in results),
            event_count=observed_total,
            output_count=output_count,
            created_at=created_at,
        )
        self._recorder.submission_completed(record)
        return self._redactor(records).redact(
            {
                "submission": record.to_dict(),
                "results": [
                    self._result_payload(result) for result in results
                ],
                "events": observed,
            }
        )

    async def _invoke(
        self, step: ScriptStep, *, wait: bool
    ) -> tuple[InteractionResult, ...]:
        """按动词调用 GameSession 高层接口；结果统一收敛为元组。"""
        session = self._session
        if session is None:
            raise RuntimeError("Studio 会话尚未启动")
        audience = step.audience or None
        if step.verb == "say":
            return await session.say(
                step.speaker,
                step.targets or None,
                step.text,
                activation=step.activation,
                interrupt=step.interrupt,
                whisper=step.whisper,
                message_role=step.message_role,
                max_depth=step.max_depth,
                speech_activation=step.speech_activation,
                wait=wait,
            )
        if step.verb == "announce":
            return await session.announce(
                step.text,
                roles=None if step.target == "all" else step.target,
                source_id=step.source_id,
                activation=step.activation,
                interrupt=step.interrupt,
                message_role=step.message_role,
                wait=wait,
                audience=audience,
                whisper=step.whisper,
                max_depth=step.max_depth,
                speech_activation=step.speech_activation,
            )
        if step.verb == "tell":
            return (
                await session.tell(
                    step.target,
                    step.text,
                    source_id=step.source_id,
                    message_role=step.message_role,
                ),
            )
        if step.verb == "notify":
            return (
                await session.notify(
                    step.target,
                    step.text,
                    source_id=step.source_id,
                    message_role=step.message_role,
                    audience=audience,
                    whisper=step.whisper,
                    max_depth=step.max_depth,
                    speech_activation=step.speech_activation,
                    wait=wait,
                ),
            )
        if step.verb == "ask":
            return (
                await session.ask(
                    step.target,
                    step.text,
                    source_id=step.source_id,
                    interrupt=step.interrupt,
                    message_role=step.message_role,
                    audience=audience,
                    whisper=step.whisper,
                    max_depth=step.max_depth,
                    speech_activation=step.speech_activation,
                    wait=wait,
                ),
            )
        if step.verb == "speak":
            return (
                await session.speak(
                    step.target,
                    note=step.note,
                    source_id=step.source_id,
                    interrupt=step.interrupt,
                    audience=audience,
                    whisper=step.whisper,
                    max_depth=step.max_depth,
                    speech_activation=step.speech_activation,
                    wait=wait,
                ),
            )
        return tuple(
            await asyncio.gather(
                *(
                    session.receive(
                        target,
                        {"text": step.text},
                        source_id=step.source_id,
                        activation=step.activation,
                        interrupt=step.interrupt,
                        message_role=step.message_role,
                        audience=audience,
                        whisper=step.whisper,
                        max_depth=step.max_depth,
                        speech_activation=step.speech_activation,
                        wait=wait,
                    )
                    for target in self._targets(step.target)
                )
            )
        )

    async def run_scene(self, scene_id: str) -> dict[str, Any]:
        """触发场景入口，并在生成回合前更新事实台账。"""
        scene = self._project.scene_map().get(scene_id)
        if scene is None:
            raise ValueError(f"场景不存在: {scene_id}")
        if not scene.participants:
            raise ValueError(f"场景没有参与者: {scene_id}")
        if self._session is None:
            raise RuntimeError("Studio 会话尚未启动")
        payload = copy.deepcopy(scene.event)
        payload.setdefault("text", scene.description or scene.name)
        payload.setdefault("kind", "scene")
        payload["scene_id"] = scene.id
        payload["revealed_facts"] = list(scene.reveals)
        text = str(payload["text"])
        message_role = str(payload.pop("message_role", "system"))
        source_id = str(payload.pop("source_id", "world"))
        activation = parse_activation(
            payload.pop("activation", "auto"), "scene.activation"
        )
        raw_audience = payload.pop("audience", None)
        if raw_audience is None or isinstance(raw_audience, str):
            audience = raw_audience
        else:
            audience = tuple(str(item) for item in raw_audience)
        whisper = bool(payload.pop("whisper", False))
        max_depth = payload.pop("max_depth", None)
        speech_activation = parse_activation(
            payload.pop("speech_activation", "auto"),
            "scene.speech_activation",
        )
        interrupt = bool(payload.pop("interrupt", False))
        session = self._session

        async def invoke() -> tuple[InteractionResult, ...]:
            """向全部参与者投递同一份开放场景载荷。"""
            return tuple(
                await asyncio.gather(
                    *(
                        session.receive(
                            participant,
                            copy.deepcopy(payload),
                            source_id=source_id,
                            activation=activation,
                            interrupt=interrupt,
                            message_role=message_role,
                            audience=audience,
                            whisper=whisper,
                            max_depth=max_depth,
                            speech_activation=speech_activation,
                            history=dict(_SCENE_HISTORY),
                        )
                        for participant in scene.participants
                    )
                )
            )

        async with self._lock:
            return await self._capture(
                label=f"scene → {scene.id}",
                text=text,
                reveals=scene.reveals,
                invoke=invoke,
            )

    async def run_script(self, index: int | None = None) -> list[dict[str, Any]]:
        """按顺序回放项目脚本；给定 index 时只执行该步。"""
        async with self._lock:
            steps = self._project.script
            if index is not None:
                if isinstance(index, bool) or not isinstance(index, int):
                    raise ValueError("脚本序号必须是整数")
                if index < 0 or index >= len(steps):
                    raise ValueError(f"脚本序号越界: {index}")
                steps = (steps[index],)
            results = []
            for step in steps:
                self._validate_step(step)
                results.append(await self._run_step(step, wait=True))
            return results

    async def update_role(self, role_id: str, updates: dict[str, Any]) -> None:
        """更新角色内容并即时写入活角色，不重建会话。"""
        async with self._lock:
            if role_id not in self._project.role_map():
                raise ValueError(f"角色不存在: {role_id}")
            allowed = set(_CONTENT_FIELDS) | set(_DICT_FIELDS)
            unknown = set(updates) - allowed
            if unknown:
                raise ValueError(
                    f"不支持的角色字段: {', '.join(sorted(unknown))}"
                )
            payload = self._project.to_dict()
            entry = next(
                item for item in payload["roles"] if item["id"] == role_id
            )
            merged = copy.deepcopy(updates)
            for key in _DICT_FIELDS:
                if key not in merged:
                    continue
                if not isinstance(merged[key], dict):
                    raise ValueError(f"角色字段 {key} 必须是对象")
                merged[key] = {
                    **copy.deepcopy(entry.get(key, {})),
                    **merged[key],
                }
            entry.update(merged)
            project = StudioProject.from_dict(payload)
            if self._session is not None:
                card = project.role_map()[role_id].to_card()
                card_updates = {
                    key: copy.deepcopy(getattr(card, key))
                    for key in _CONTENT_FIELDS
                    if key in merged
                }
                configs = project.role_map()[role_id].to_config()["configs"]
                config_updates = {
                    config_key: copy.deepcopy(configs[config_key])
                    for field, config_key in _CONFIG_FIELDS.items()
                    if field in merged
                }
                if config_updates:
                    card_updates["configs"] = config_updates
                self._session.update_role_card(role_id, card_updates)
            self._project = project
            self._dirty = True

    async def create_role(self, role: dict[str, Any]) -> None:
        """新增角色并立即打开活节点；角色 id 重复由项目校验拒绝。"""
        if not isinstance(role, dict):
            raise ValueError("role 必须是对象")
        role_id = role.get("id")
        if not isinstance(role_id, str) or not role_id:
            raise ValueError("role.id 必须是非空字符串")
        async with self._lock:
            reused = any(
                str(record.data.get("role_id", "")) == role_id
                for record in self._store.read(kind="role_opened")
            )
            if reused:
                raise ValueError(
                    f"角色 id 已存在于记录流，请使用新 id: {role_id}"
                )
            payload = self._project.to_dict()
            payload["roles"].append(copy.deepcopy(role))
            project = StudioProject.from_dict(payload)
            spec = project.role_map()[role_id]
            if self._session is not None:
                await self._session.open_role(
                    spec.to_card(), **spec.to_config()
                )
            self._project = project
            self._dirty = True

    async def delete_role(self, role_id: str) -> None:
        """删除未被引用的角色；仍被通道/事实/场景/脚本引用时明确拒绝。"""
        async with self._lock:
            roles = self._project.role_map()
            if role_id not in roles:
                raise ValueError(f"角色不存在: {role_id}")
            if len(roles) <= 1:
                raise ValueError("项目至少需要保留一个角色")
            references: list[str] = []
            for channel in self._project.channels:
                if role_id in {channel.source, channel.target}:
                    references.append(
                        f"通道 {channel.source} -> {channel.target}"
                    )
            for fact in self._project.facts:
                if role_id in fact.known_by:
                    references.append(f"事实 {fact.id}.known_by")
                if role_id in fact.reveal_to:
                    references.append(f"事实 {fact.id}.reveal_to")
            for scene in self._project.scenes:
                if role_id in scene.participants:
                    references.append(f"场景 {scene.id}.participants")
                event_audience = scene.event.get("audience")
                if isinstance(event_audience, str):
                    event_audience = (event_audience,)
                if event_audience and role_id in event_audience:
                    references.append(f"场景 {scene.id}.event.audience")
            for index, step in enumerate(self._project.script, start=1):
                if step.target == role_id:
                    references.append(f"脚本第 {index} 步.target")
                if step.speaker == role_id:
                    references.append(f"脚本第 {index} 步.speaker")
                if role_id in step.targets:
                    references.append(f"脚本第 {index} 步.targets")
                if role_id in step.audience:
                    references.append(f"脚本第 {index} 步.audience")
            if references:
                shown = "；".join(references[:8])
                more = "…" if len(references) > 8 else ""
                raise ValueError(f"角色仍被引用，请先解除: {shown}{more}")
            payload = self._project.to_dict()
            payload["roles"] = [
                item for item in payload["roles"] if item.get("id") != role_id
            ]
            payload["role_views"].pop(role_id, None)
            project = StudioProject.from_dict(payload)
            if self._session is not None:
                await self._session.close_role(
                    role_id,
                    reason="studio_delete",
                    drain=True,
                    drain_timeout=5.0,
                )
            if self._adapter is not None:
                self._adapter.forget_role(role_id)
            self._project = project
            self._ledger.forget_role(role_id)
            self._dirty = True

    async def save_scene(self, scene: dict[str, Any]) -> None:
        """新增或覆盖一个场景并校验项目引用。"""
        async with self._lock:
            data = self._project.to_dict()
            scene_id = scene.get("id")
            scenes = data["scenes"]
            for index, item in enumerate(scenes):
                if item.get("id") == scene_id:
                    scenes[index] = copy.deepcopy(scene)
                    break
            else:
                scenes.append(copy.deepcopy(scene))
            self._project = StudioProject.from_dict(data)
            self._dirty = True

    async def save_script_step(
        self, step: dict[str, Any], index: int | None = None
    ) -> None:
        """追加或替换一条剧情步骤；index 为空时追加到末尾。"""
        if not isinstance(step, dict):
            raise ValueError("step 必须是对象")
        async with self._lock:
            payload = self._project.to_dict()
            script = payload["script"]
            if index is None:
                script.append(copy.deepcopy(step))
            else:
                _check_index(index, len(script), "脚本序号")
                script[index] = copy.deepcopy(step)
            self._project = StudioProject.from_dict(payload)
            self._dirty = True

    async def delete_script_step(self, index: int) -> None:
        """删除指定剧情步骤。"""
        async with self._lock:
            payload = self._project.to_dict()
            script = payload["script"]
            _check_index(index, len(script), "脚本序号")
            del script[index]
            self._project = StudioProject.from_dict(payload)
            self._dirty = True

    async def move_script_step(self, index: int, offset: int) -> None:
        """按 offset（-1 或 1）移动一条剧情步骤。"""
        if offset not in (-1, 1):
            raise ValueError("offset 必须是 -1 或 1")
        async with self._lock:
            payload = self._project.to_dict()
            script = payload["script"]
            _check_index(index, len(script), "脚本序号")
            target = index + offset
            _check_index(target, len(script), "目标序号")
            script[index], script[target] = script[target], script[index]
            self._project = StudioProject.from_dict(payload)
            self._dirty = True

    async def save_fact(self, fact: dict[str, Any]) -> None:
        """新增或替换事实，并立即按项目 + 已记录揭示刷新台账。"""
        if not isinstance(fact, dict):
            raise ValueError("fact 必须是对象")
        async with self._lock:
            payload = self._project.to_dict()
            facts = payload["facts"]
            fact_id = fact.get("id")
            if not isinstance(fact_id, str) or not fact_id:
                raise ValueError("fact.id 必须是非空字符串")
            for index, item in enumerate(facts):
                if item.get("id") == fact_id:
                    facts[index] = copy.deepcopy(fact)
                    break
            else:
                facts.append(copy.deepcopy(fact))
            project = StudioProject.from_dict(payload)
            reveals, _ = self._recorder.rebuild()
            revealed = next(
                (holders for known_id, holders in reveals if known_id == fact_id),
                (),
            )
            role_ids = set(project.role_map())
            self._ledger.put(
                project.fact_map()[fact_id],
                (holder for holder in revealed if holder in role_ids),
            )
            self._project = project
            self._dirty = True

    async def delete_fact(self, fact_id: str) -> None:
        """删除一条事实；仍被场景或脚本引用时拒绝。"""
        async with self._lock:
            payload = self._project.to_dict()
            if fact_id not in self._project.fact_map():
                raise ValueError(f"事实不存在: {fact_id}")
            payload["facts"] = [
                item for item in payload["facts"] if item.get("id") != fact_id
            ]
            self._project = StudioProject.from_dict(payload)
            self._ledger.remove(fact_id)
            self._dirty = True

    async def save_channel(self, channel: dict[str, Any]) -> None:
        """新增或替换通道，并在运行中同步增删活边。"""
        if not isinstance(channel, dict):
            raise ValueError("channel 必须是对象")
        source = channel.get("source")
        target = channel.get("target")
        if not isinstance(source, str) or not source:
            raise ValueError("channel.source 必须是非空字符串")
        if not isinstance(target, str) or not target:
            raise ValueError("channel.target 必须是非空字符串")
        config = {
            key: copy.deepcopy(value)
            for key, value in channel.items()
            if key not in {"source", "target"}
        }
        async with self._lock:
            payload = self._project.to_dict()
            channels = payload["channels"]
            entry = {"source": source, "target": target, **config}
            for index, item in enumerate(channels):
                if item.get("source") == source and item.get("target") == target:
                    channels[index] = entry
                    break
            else:
                channels.append(entry)
            project = StudioProject.from_dict(payload)
            if self._session is not None:
                await self._session.update_edge(
                    source, target, copy.deepcopy(config)
                )
            self._project = project
            self._dirty = True

    async def delete_channel(self, source: str, target: str) -> None:
        """删除一条通道，并在运行中移除活边。"""
        async with self._lock:
            payload = self._project.to_dict()
            channels = payload["channels"]
            remaining = [
                item
                for item in channels
                if not (
                    item.get("source") == source
                    and item.get("target") == target
                )
            ]
            if len(remaining) == len(channels):
                raise ValueError(f"通道不存在: {source} -> {target}")
            payload["channels"] = remaining
            project = StudioProject.from_dict(payload)
            if self._session is not None:
                await self._session.update_edge(source, target, None)
            self._project = project
            self._dirty = True

    async def delete_scene(self, scene_id: str) -> None:
        """删除一个场景。"""
        async with self._lock:
            payload = self._project.to_dict()
            scenes = payload["scenes"]
            remaining = [
                item for item in scenes if item.get("id") != scene_id
            ]
            if len(remaining) == len(scenes):
                raise ValueError(f"场景不存在: {scene_id}")
            payload["scenes"] = remaining
            self._project = StudioProject.from_dict(payload)
            self._dirty = True

    async def save(self) -> None:
        """把当前项目写回加载路径。"""
        async with self._lock:
            if self._project_path is None:
                raise ValueError("当前 Studio 运行时没有项目文件路径")
            save_project(self._project, self._project_path)
            self._dirty = False

    def _redactor(self, records: list[Any] | None = None) -> Redactor:
        """构造覆盖项目配置与全部已知记录的脱敏器。"""
        redactor = Redactor()
        redactor.learn(self._project.to_dict())
        source = self._store.read() if records is None else records
        for record in source:
            redactor.learn(record.data)
        return redactor

    def _record_projection(self) -> _SnapshotProjection:
        """按记录水位与项目对象复用事件、步骤与脱敏投影。"""
        seq = self._store.latest_seq
        cached = self._snapshot_projection
        if (
            cached is not None
            and cached.record_seq == seq
            and cached.project is self._project
        ):
            return cached
        records = self._store.read()
        redactor = self._redactor(records)
        events, events_total = self._recorder.events(
            records=records, redactor=redactor
        )
        steps, steps_total = self._recorder.steps(records=records)
        projection = _SnapshotProjection(
            record_seq=seq,
            project=self._project,
            redactor=redactor,
            events=events,
            events_total=events_total,
            steps=steps,
            steps_total=steps_total,
        )
        self._snapshot_projection = projection
        return projection

    async def snapshot_locked(self) -> dict[str, Any]:
        """在 mutation 锁内返回一致性快照；跨线程读取必须使用此入口。"""
        async with self._lock:
            return self.snapshot()

    async def revision_locked(self) -> str:
        """在 mutation 锁内返回轻量修订号；供 SSE 判断是否需要刷新。"""
        async with self._lock:
            return self.revision()

    def revision(self) -> str:
        """返回项目、运行状态与记录水位的稳定短哈希。"""
        raw = json.dumps(
            {
                "record_seq": self._store.latest_seq,
                "dirty": self._dirty,
                "running": self.running,
                "profile": self._profile.name,
                "project": self._project.to_dict(),
            },
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        )
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]

    def snapshot(self) -> dict[str, Any]:
        """返回 UI 所需的项目、运行、知识与有界事件快照。"""
        session_snapshot = (
            self._session.snapshot() if self._session is not None else {}
        )
        outputs = self._adapter.outputs if self._adapter is not None else []
        submissions = self._recorder.submissions
        submission_total = self._recorder.submission_total
        projection = self._record_projection()
        redactor = projection.redactor
        events = projection.events
        event_window_total = projection.events_total
        steps = projection.steps
        steps_total = projection.steps_total
        return redactor.redact({
            "project": self._project.to_dict(),
            "project_dirty": self._dirty,
            "profile": {
                "name": self._profile.name,
                "label": self._profile.label,
                "description": self._profile.description,
                "preset": self._profile.preset,
                "catalog": profile_catalog(),
            },
            "running": self.running,
            "session": session_snapshot,
            "outputs": [
                output.to_dict() for output in outputs[-_OUTPUT_WINDOW:]
            ],
            "outputs_total": len(outputs),
            "submissions": [
                item.to_dict() for item in submissions[-_SUBMISSION_WINDOW:]
            ],
            "submissions_total": submission_total,
            "changes": [
                item.to_dict() for item in self._recorder.changes
            ],
            "changes_total": self._recorder.change_total,
            "script_verbs": list(SCRIPT_VERBS),
            "events": events,
            "events_total": event_window_total,
            "steps": steps,
            "steps_total": steps_total,
            "facts": [
                {
                    **fact.to_dict(),
                    "holders": list(self._ledger.holders(fact.id)),
                }
                for fact in self._project.facts
            ],
        })

    async def import_state(self, state: dict[str, Any]) -> None:
        """用导出文件整体替换项目、记录流、世界状态与知识台账。

        记录序号原样保留，角色历史与回合账本因此能继续对账；导入后立即按新
        项目与记录重建会话。当前记录存储必须支持 `replace_records`。
        """
        if not isinstance(state, dict):
            raise ValueError("导入状态必须是对象")
        project_data = state.get("project")
        if not isinstance(project_data, dict):
            raise ValueError("导入状态缺少 project")
        project = StudioProject.from_dict(project_data)
        records = _records_from_export(state.get("records"))
        replace = getattr(self._store, "replace_records", None)
        if not callable(replace):
            raise ValueError("当前记录存储不支持整份状态导入")
        game = state.get("game")
        if game is not None:
            if not isinstance(game, dict):
                raise ValueError("state.game 必须是对象")
            if not isinstance(game.get("state", {}), dict):
                raise ValueError("state.game.state 必须是对象")
            if not isinstance(game.get("role_views", {}), dict):
                raise ValueError("state.game.role_views 必须是对象")
        knowledge = state.get("knowledge") or {}
        if not isinstance(knowledge, dict):
            raise ValueError("state.knowledge 必须是对象")
        role_ids = set(project.role_map())
        fact_ids = set(project.fact_map())
        known_by = {
            fact_id: [
                holder
                for holder in holders
                if isinstance(holder, str) and holder in role_ids
            ]
            for fact_id, holders in knowledge.items()
            if fact_id in fact_ids and isinstance(holders, list)
        }
        async with self._lock:
            await self._stop_unlocked()
            self._clear_derived_files()
            replace(records)
            self._recorder.reset()
            self._profile = get_profile(project.profile)
            self._project = project
            self._initial_project = project
            self._dirty = True
            self._adapter = None
            self._provider = None
            self._skills = None
            self._snapshot_projection = None
            self._ledger.reset(project.fact_map(), known_by)
            self._replay()
            await self._start_unlocked(previous_state=game)

    async def export_state(self) -> dict[str, Any]:
        """在空闲点导出项目、游戏状态、历史与知识台账。"""
        async with self._lock:
            if self._session is not None:
                await self._session.wait_idle()
            records: dict[str, list[Any]] = {}
            for record in self._store.read():
                role_id = str(record.data.get("role_id", "session"))
                records.setdefault(role_id, []).append(to_jsonable(record))
            return {
                "saved_at": time.time(),
                "project": self._project.to_dict(),
                "game": self._adapter.export_state() if self._adapter else {},
                "records": records,
                "knowledge": self._ledger.projection(),
            }


def open_runtime(path: str | Path, *, save_dir: str | Path | None = None) -> StudioRuntime:
    """加载项目并创建尚未启动的 Studio 运行时。"""
    source = Path(path)
    project_path = source / "project.json" if source.is_dir() else source
    return StudioRuntime(
        load_project(project_path),
        project_path=project_path,
        save_dir=save_dir,
    )
