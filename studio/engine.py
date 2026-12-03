"""Studio 独立运行时：装配现有框架并增加项目编辑、追踪与回放。

Studio 不修改对话核心；它拥有 GameSession、provider、事件订阅和角色存储，负责
把项目配置映射为框架装配，并把运行事实转换为 UI 可消费的快照。
"""

from __future__ import annotations

import asyncio
import copy
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from conversation.role.store.record_store import JsonRecordStore, MemoryRecordStore
from conversation.role.types import to_jsonable
from conversation.types import Activation
from inbound.adapters import BroadcastAdapter, EngineEvent
from pipeline import GameSession, build_game_session
from pipeline.channels import ChannelPlan, apply_channel_plan
from studio.game import StudioAdapter
from studio.context import build_context_builder
from studio.profiles import ProfileDefinition, get_profile, profile_catalog
from studio.project import (
    FactSpec,
    StudioProject,
    load_project,
    parse_activation,
    save_project,
)
from studio.providers import build_provider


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
        self._facts: dict[str, FactSpec] = project.fact_map()
        self._known_by = {fact.id: set(fact.known_by) for fact in project.facts}
        self._submissions: list[SubmissionRecord] = []
        self._lock = asyncio.Lock()
        self._store = (
            JsonRecordStore(Path(save_dir) / "records.jsonl")
            if save_dir is not None
            else MemoryRecordStore()
        )
        self._rebuild_derived_state()
        self._project_path = Path(project_path) if project_path is not None else None
        self._session: GameSession | None = None
        self._adapter: StudioAdapter | None = None
        self._provider: Any = None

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

    def _rebuild_derived_state(self) -> None:
        """从记录重建提交摘要、输出与事实知识台账。"""
        records = self._store.read()
        completed = {
            str(record.data.get("id")): record.data
            for record in records
            if record.kind == "submission_completed"
        }
        submissions = []
        for record in records:
            if record.kind != "submission_started":
                continue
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
        self._submissions = submissions
        for record in records:
            if record.kind != "input_received":
                continue
            data = record.data
            role_id = data.get("target_id")
            payload = data.get("data")
            if not isinstance(role_id, str) or not isinstance(payload, dict):
                continue
            for fact_id in payload.get("revealed_facts", ()):
                if fact_id in self._facts:
                    self._known_by.setdefault(str(fact_id), set()).add(role_id)

    async def start(self) -> None:
        """装配并打开项目中的全部角色。"""
        if self._session is not None:
            return
        await self._build_session()

    async def stop(self) -> None:
        """停止当前会话并撤销事件订阅，失败时也释放运行时句柄。"""
        session = self._session
        if session is None:
            return
        try:
            await session.stop()
        finally:
            self._session = None

    async def _build_session(self, previous_state: dict[str, Any] | None = None) -> None:
        """创建新会话；失败时保证已创建资源被清理。"""
        adapter = StudioAdapter(self._project.state, self._project.role_views)
        if previous_state is not None:
            adapter.import_state(previous_state)
        action_records = [
            record.data
            for record in self._store.read(kind="action_result")
        ]
        if action_records:
            adapter.restore_outputs(action_records)
        provider = build_provider(
            self._project.provider,
            speech_only=self._profile.speech_only,
        )
        channels = ChannelPlan()
        for channel in self._project.channels:
            channels.add(channel.source, channel.target, **channel.config)
        builder = build_context_builder(
            self._project,
            self._profile,
            self._facts,
            self._known_by,
        )
        resolver = BroadcastAdapter(
            lambda event: [event.audience] if event.audience else []
        )
        session = build_game_session(
            adapter=adapter,
            input_adapter=resolver,
            llm_provider=provider,
            context_builder=builder,
            record_store=self._store,
            preset=self._profile.preset,
            channel_permissions=channels.permissions,
            **self._profile.override_dict(),
        )
        self._adapter = adapter
        self._provider = provider
        self._session = session
        try:
            await session.start()
            await apply_channel_plan(session, channels)
            for role in self._project.roles:
                await session.open_role(role.to_card(), **role.to_config())
        except Exception:
            self._session = None
            await session.stop()
            raise

    def _record_events(self, after_seq: int = 0) -> list[dict[str, Any]]:
        """把记录流投影为 UI 可消费的事件快照。"""
        records = self._store.read(after_seq=after_seq)
        if len(records) > 2000:
            records = records[-2000:]
        return [
            {
                "sequence": record.seq,
                "name": record.kind,
                "type": record.kind,
                "data": to_jsonable(record.data),
            }
            for record in records
        ]

    async def reset(self) -> None:
        """恢复初始世界与知识状态，并清空追踪和输出。"""
        await self.stop()
        self._clear_store()
        self._project = replace(
            self._project,
            state=copy.deepcopy(self._initial_project.state),
            role_views=copy.deepcopy(self._initial_project.role_views),
        )
        self._known_by = {
            fact.id: set(fact.known_by) for fact in self._project.facts
        }
        self._submissions.clear()
        self._adapter = None
        await self.start()
        self._submissions.clear()

    def _clear_store(self) -> None:
        """清空角色历史存储。"""
        if isinstance(self._store, MemoryRecordStore):
            self._store.clear()
            return
        self._store.clear()

    async def set_profile(self, profile: str) -> None:
        """切换策略模板并保留当前世界、历史与输出。"""
        selected = get_profile(profile)
        await self.stop()
        self._profile = selected
        self._project = replace(self._project, profile=selected.name)
        await self._build_session(self._adapter.export_state() if self._adapter else None)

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
        mode = parse_activation(activation)
        targets = self._targets(audience)
        return await self._submit_targets(
            targets,
            text,
            audience=audience,
            message_role=message_role,
            source_id=source_id,
            activation=mode,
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
        """串行提交目标列表并收集对应事件窗口。"""
        if self._session is None:
            raise RuntimeError("Studio 会话尚未启动")
        if not text:
            raise ValueError("输入文本不能为空")
        self._reveal(reveals)
        async with self._lock:
            submission_id = uuid.uuid4().hex
            created_at = time.time()
            existing = self._store.read()
            start_sequence = existing[-1].seq if existing else 0
            self._store.append(
                "submission_started",
                {
                    "id": submission_id,
                    "audience": audience,
                    "text": text,
                    "created_at": created_at,
                },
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
            observed = self._record_events(start_sequence)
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
                event_count=len(observed),
                output_count=output_count,
                created_at=created_at,
            )
            self._store.append(
                "submission_completed",
                {"id": submission_id, **record.to_dict()},
            )
            self._submissions.append(record)
            return {
                "submission": record.to_dict(),
                "results": to_jsonable(results),
                "events": observed,
            }

    @staticmethod
    def _submission_status(
        events: list[dict[str, Any]], results: list[Any]
    ) -> str:
        """从事件与结果派生便于 UI 理解的提交状态。"""
        names = {event["name"] for event in events}
        if "turn_completed" in names:
            return "completed"
        if "turn_admitted" in names and not any(results):
            return "rejected"
        if names & {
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

    def _reveal(self, fact_ids: tuple[str, ...]) -> None:
        """在回合生成前把事实标记给指定角色。"""
        for fact_id in fact_ids:
            fact = self._facts.get(fact_id)
            if fact is None:
                raise ValueError(f"事实不存在: {fact_id}")
            self._known_by.setdefault(fact_id, set()).update(fact.reveal_to)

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
        return [
            await self.submit(
                step.audience,
                step.text,
                message_role=step.message_role,
                source_id=step.source_id,
                activation=step.activation,
                reveals=step.reveals,
            )
            for step in self._project.script
        ]

    async def update_role(self, role_id: str, updates: dict[str, Any]) -> None:
        """更新角色内容并重建会话以应用新上下文。"""
        if role_id not in self._project.role_map():
            raise ValueError(f"角色不存在: {role_id}")
        data = self._project.to_dict()
        allowed = {"name", "persona", "goals", "data", "context", "tools", "plugin_config"}
        unknown = set(updates) - allowed
        if unknown:
            raise ValueError(f"不支持的角色字段: {', '.join(sorted(unknown))}")
        for role in data["roles"]:
            if role["id"] == role_id:
                project_updates = copy.deepcopy(updates)
                for key in ("data", "context", "tools", "plugin_config"):
                    if key in project_updates:
                        project_updates[key] = {
                            **copy.deepcopy(role.get(key, {})),
                            **project_updates[key],
                        }
                role.update(project_updates)
                break
        if self._session is not None:
            card_updates = {
                key: copy.deepcopy(value)
                for key, value in updates.items()
                if key in {"name", "persona", "goals", "data"}
            }
            configs = {}
            if "context" in updates:
                configs["context"] = copy.deepcopy(updates["context"])
            if "tools" in updates:
                configs["tool"] = copy.deepcopy(updates["tools"])
            if "plugin_config" in updates:
                configs["plugin"] = copy.deepcopy(updates["plugin_config"])
            if configs:
                card_updates["configs"] = configs
            self._session.update_role_card(role_id, card_updates)
        await self._replace_project(StudioProject.from_dict(data))

    async def _replace_project(self, project: StudioProject) -> None:
        """保存运行状态后应用新项目定义。"""
        if self._adapter is not None:
            project = replace(
                project,
                state=copy.deepcopy(self._adapter.state),
                role_views=copy.deepcopy(self._adapter.role_views),
            )
        await self.stop()
        self._project = project
        self._profile = get_profile(project.profile)
        self._facts = project.fact_map()
        for fact in project.facts:
            self._known_by.setdefault(fact.id, set()).update(fact.known_by)
        await self._build_session(self._adapter.export_state() if self._adapter else None)

    async def save_scene(self, scene: dict[str, Any]) -> None:
        """新增或覆盖一个场景并校验项目引用。"""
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

    def save(self) -> None:
        """把当前项目写回加载路径。"""
        if self._project_path is None:
            raise ValueError("当前 Studio 运行时没有项目文件路径")
        save_project(self._project, self._project_path)

    def snapshot(self) -> dict[str, Any]:
        """返回 UI 所需的项目、运行、知识与事件快照。"""
        session_snapshot = self._session.snapshot() if self._session is not None else {}
        return {
            "project": self._project.to_dict(),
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
                output.to_dict() for output in (self._adapter.outputs if self._adapter else [])
            ],
            "submissions": [item.to_dict() for item in self._submissions],
            "events": self._record_events(),
            "facts": [
                {
                    **fact.to_dict(),
                    "holders": sorted(self._known_by.get(fact.id, set())),
                }
                for fact in self._project.facts
            ],
        }

    async def export_state(self) -> dict[str, Any]:
        """在空闲点导出项目、游戏状态、历史与知识台账。"""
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
            "knowledge": {
                fact_id: sorted(holders)
                for fact_id, holders in self._known_by.items()
            },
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
