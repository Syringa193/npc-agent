"""Studio 独立运行时：装配现有框架并增加项目编辑、追踪与回放。

Studio 不修改对话核心；它拥有 GameSession、provider、事件订阅和角色存储，负责
把项目配置映射为框架装配，并把运行事实转换为 UI 可消费的快照。所有写操作共用
一把 mutation 锁，避免 HTTP 并发请求在会话重建与提交之间交错。
"""

from __future__ import annotations

import asyncio
import copy
import shutil
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from conversation.role.store.record_store import (
    MemoryRecordStore,
    SqliteRecordStore,
)
from conversation.role.types import to_jsonable
from conversation.types import Activation
from inbound.adapters import EngineEvent
from pipeline import GameSession
from studio.assembly import build_assembly
from studio.game import StudioAdapter
from studio.ledger import FactLedger
from studio.profiles import ProfileDefinition, get_profile, profile_catalog
from studio.project import (
    StudioProject,
    load_project,
    parse_activation,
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
        """从记录重放提交摘要与事实揭示。"""
        for fact_id, holders in self._recorder.rebuild():
            self._ledger.apply(fact_id, holders)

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
        message_role: str = "user",
        source_id: str = "player",
        activation: Activation | str = Activation.AUTO,
        reveals: tuple[str, ...] = (),
        wait: bool = True,
    ) -> dict[str, Any]:
        """向一个或全部角色提交输入，并返回本次事件切片。"""
        async with self._lock:
            return await self._submit_targets(
                self._targets(audience),
                text,
                audience=audience,
                message_role=message_role,
                source_id=source_id,
                activation=parse_activation(activation),
                reveals=reveals,
                payload={"text": text},
                wait=wait,
            )

    async def _submit_targets(
        self,
        targets: tuple[str, ...],
        text: str,
        *,
        audience: str,
        message_role: str,
        source_id: str,
        activation: Activation,
        reveals: tuple[str, ...],
        payload: dict[str, Any],
        wait: bool,
    ) -> dict[str, Any]:
        """串行提交目标列表并收集对应事件窗口；调用方必须持有 mutation 锁。"""
        if self._session is None:
            raise RuntimeError("Studio 会话尚未启动")
        if not text:
            raise ValueError("输入文本不能为空")
        if message_role not in {"user", "system"}:
            raise ValueError("message_role 必须是 user 或 system")
        if not source_id:
            raise ValueError("source_id 不能为空")
        facts = self._project.fact_map()
        unknown = [fact_id for fact_id in reveals if fact_id not in facts]
        if unknown:
            raise ValueError(
                f"事实不存在: {', '.join(sorted(set(unknown)))}"
            )
        start_sequence = self._recorder.latest_seq()
        for fact_id in reveals:
            added = self._ledger.reveal(fact_id)
            if added:
                self._recorder.reveal(fact_id, added)
        submission_id = uuid.uuid4().hex
        created_at = time.time()
        self._recorder.submission_started(
            submission_id, audience, text, created_at
        )
        output_start = len(self._adapter.outputs) if self._adapter else 0
        event_payload = copy.deepcopy(payload)
        event_payload["text"] = text
        event_payload["revealed_facts"] = list(reveals)
        events = [
            EngineEvent(
                source_id=source_id,
                audience=target,
                payload=copy.deepcopy(event_payload),
                message_role=message_role,
                activation=activation,
                meta={"studio_submission_id": submission_id},
            )
            for target in targets
        ]
        results = await self._session.submit_engine_batch(events)
        if wait:
            await self._session.wait_idle()
        records = self._store.read()
        observed, observed_total = self._recorder.events(
            start_sequence, records=records
        )
        status = self._submission_status(observed, results)
        output_count = (
            len(self._adapter.outputs) - output_start if self._adapter else 0
        )
        record = SubmissionRecord(
            id=submission_id,
            audience=audience,
            text=text,
            status=status,
            result_count=sum(result is not None for result in results),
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

    @staticmethod
    def _result_payload(result: Any) -> dict[str, Any] | None:
        """把内存 TurnResult 投影为包含派生视图的 JSON 字典。"""
        if result is None:
            return None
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

    async def run_scene(self, scene_id: str) -> dict[str, Any]:
        """触发场景入口，并在生成回合前更新事实台账。"""
        scene = self._project.scene_map().get(scene_id)
        if scene is None:
            raise ValueError(f"场景不存在: {scene_id}")
        if not scene.participants:
            raise ValueError(f"场景没有参与者: {scene_id}")
        payload = copy.deepcopy(scene.event)
        payload.setdefault("text", scene.description or scene.name)
        payload.setdefault("kind", "scene")
        payload["scene_id"] = scene.id
        async with self._lock:
            return await self._submit_targets(
                scene.participants,
                str(payload["text"]),
                audience=scene.id,
                message_role=str(payload.pop("message_role", "system")),
                source_id=str(payload.pop("source_id", "world")),
                activation=parse_activation(
                    payload.pop("activation", "auto"), "scene.activation"
                ),
                reveals=scene.reveals,
                payload=payload,
                wait=True,
            )

    async def run_script(self) -> list[dict[str, Any]]:
        """按顺序回放项目脚本。"""
        results = []
        async with self._lock:
            for step in self._project.script:
                results.append(
                    await self._submit_targets(
                        self._targets(step.audience),
                        step.text,
                        audience=step.audience,
                        message_role=step.message_role,
                        source_id=step.source_id,
                        activation=step.activation,
                        reveals=step.reveals,
                        payload={"text": step.text},
                        wait=True,
                    )
                )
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
