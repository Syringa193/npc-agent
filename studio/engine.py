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
import os
import shutil
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Awaitable, Callable

from pipeline import (
    Activation,
    ContextBuilt,
    GameSession,
    InteractionResult,
    Record,
    events as pipeline_events,
    open_record_store,
    to_jsonable,
)
from studio.assembly import build_assembly
from studio.game import OutputRecord, StudioAdapter
from studio.ledger import FactLedger
from studio.profiles import ProfileDefinition, get_profile, profile_catalog
from studio.project import (
    BEAT_VERBS,
    SCRIPT_VERBS,
    SceneSpec,
    ScriptStep,
    StudioProject,
    load_project,
    needs_migration,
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
_RUN_STATE_FILE = "run-state.json"
_LIVE_VERB_LABELS = {
    "receive": "发送",
    "ask": "提问",
    "notify": "通知",
    "tell": "告知",
    "speak": "说话",
    "say": "剧本台词",
    "announce": "宣告",
    "environment": "环境事件",
    "end": "结束时刻",
}


def _check_index(value: int, length: int, label: str) -> None:
    """校验列表序号；布尔值不算整数。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label}必须是整数")
    if value < 0 or value >= length:
        raise ValueError(f"{label}越界: {value}")


def _scene_beat_count(scene: SceneSpec | None) -> int:
    """统计场景全部回合中的节拍数。"""
    if scene is None:
        return 0
    return sum(len(round_item.beats) for round_item in scene.rounds)


def _beats_done(
    scene: SceneSpec | None, round_cursor: int, beat_cursor: int
) -> int:
    """统计已走过的节拍数，用于进度展示。"""
    if scene is None:
        return 0
    done = sum(
        len(round_item.beats)
        for round_item in scene.rounds[:round_cursor]
    )
    if round_cursor < len(scene.rounds):
        done += min(beat_cursor, len(scene.rounds[round_cursor].beats))
    return done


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
        project_dir: str | Path | None = None,
        save_dir: str | Path | None = None,
        autosave: bool = True,
    ) -> None:
        """绑定项目与可选持久化位置，尚未启动会话。"""
        self._initial_project = project
        self._project = project
        self._profile: ProfileDefinition = get_profile(project.profile)
        self._autosave = autosave
        self._project_dir = (
            Path(project_dir).expanduser().resolve()
            if project_dir is not None
            else None
        )
        resolved_save = (
            Path(save_dir).expanduser().resolve()
            if save_dir is not None
            else self._project_dir
        )
        self._save_dir = resolved_save
        self._store = (
            open_record_store(
                "sqlite", resolved_save / "records.sqlite3"
            )
            if resolved_save is not None
            else open_record_store("memory")
        )
        self._recorder = StudioRecorder(self._store)
        self._ledger = FactLedger.from_project(project)
        self._dirty = False
        self._lock = asyncio.Lock()
        self._project_path = Path(project_path) if project_path is not None else None
        self._migration_backup = None
        if self._project_path is not None:
            backup = self._project_path.with_name(
                self._project_path.name + ".bak"
            )
            if backup.is_file():
                self._migration_backup = backup
        self._run_state_path = (
            self._project_dir / _RUN_STATE_FILE
            if self._project_dir is not None
            else (
                resolved_save / _RUN_STATE_FILE
                if resolved_save is not None
                else None
            )
        )
        self._path: list[str] = []
        self._current_node = ""
        self._round_cursor = 0
        self._beat_cursor = 0
        self._scene_entered = False
        self._awaiting_branch = False
        self._last_beat: dict[str, Any] | None = None
        self._output_marker = 0
        self._session: GameSession | None = None
        self._adapter: StudioAdapter | None = None
        self._provider: Any = None
        self._skills: Any = None
        self._context_cache: dict[str, dict[str, Any]] = {}
        self._context_unsubscribe: Callable[[], None] | None = None
        self._action_unsubscribe: Callable[[], None] | None = None
        self._live_seq = 0
        self._live_events: list[dict[str, Any]] = []
        self._live_active = False
        self._live_context: dict[str, Any] = {}
        self._snapshot_projection: _SnapshotProjection | None = None
        self._replay()
        self._load_run_state()
        self._normalize_story_state()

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

    @property
    def busy(self) -> bool:
        """表示是否有 mutation 正在执行；读取不等待锁。"""
        return self._lock.locked()

    def live_payload(self) -> dict[str, Any]:
        """返回不占 mutation 锁的轻量 live 事件流，供 SSE 推送。"""
        return {
            "seq": self._live_seq,
            "active": self._live_active,
            "context": copy.deepcopy(self._live_context),
            "events": [copy.deepcopy(event) for event in self._live_events],
        }

    def _replay(self) -> None:
        """从记录重放提交摘要、事实揭示与字段变化。"""
        role_ids = set(self._project.role_map())
        reveals, _ = self._recorder.rebuild()
        for fact_id, holders in reveals:
            self._ledger.apply(
                fact_id, (holder for holder in holders if holder in role_ids)
            )

    def _load_run_state(self) -> None:
        """恢复上次的故事推进位置；损坏或过期时从开头开始。"""
        if self._run_state_path is None or not self._run_state_path.is_file():
            return
        try:
            raw = json.loads(self._run_state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        self._apply_run_state(raw)

    def _apply_run_state(self, raw: Any) -> None:
        """校验并应用故事树游标；旧版平铺游标映射到回合游标。"""
        if not isinstance(raw, dict):
            return
        tree = self._project.story_tree
        path = raw.get("path", [])
        current = raw.get("current_node", "")
        awaiting = raw.get("awaiting_branch", False)
        output_marker = raw.get("output_marker", 0)
        last_beat = self._parse_last_beat(raw.get("last_beat"))
        has_round_cursor = "round_cursor" in raw
        round_cursor = raw.get("round_cursor", 0)
        beat_cursor = raw.get("beat_cursor", 0)
        if not has_round_cursor:
            round_cursor = beat_cursor
            beat_cursor = 0
        if not isinstance(path, list) or not all(
            isinstance(node_id, str) for node_id in path
        ):
            return
        if not isinstance(current, str):
            return
        for value in (round_cursor, beat_cursor, output_marker):
            if isinstance(value, bool) or not isinstance(value, int):
                return
            if value < 0:
                return
        if not isinstance(awaiting, bool):
            return
        if not tree.nodes:
            if path or current or round_cursor or beat_cursor or awaiting:
                return
            self._path = []
            self._current_node = ""
            self._round_cursor = 0
            self._beat_cursor = 0
            self._scene_entered = False
            self._awaiting_branch = False
            self._last_beat = None
            self._output_marker = output_marker
            return
        nodes = tree.node_map()
        if current:
            if current not in nodes:
                return
            if tree.path_to(current) != path:
                return
            scene = self._project.scene_map().get(nodes[current].scene_id)
            if scene is None or round_cursor > len(scene.rounds):
                return
            if round_cursor < len(scene.rounds):
                if beat_cursor > len(scene.rounds[round_cursor].beats):
                    return
            elif beat_cursor:
                return
        else:
            if awaiting or round_cursor or beat_cursor:
                return
            if path and (
                path[-1] not in nodes
                or tree.path_to(path[-1]) != path
            ):
                return
        self._path = list(path)
        self._current_node = current
        self._round_cursor = round_cursor
        self._beat_cursor = beat_cursor
        self._scene_entered = bool(current) and (
            round_cursor > 0 or beat_cursor > 0
        )
        self._awaiting_branch = awaiting
        self._last_beat = last_beat
        self._output_marker = output_marker

    def _parse_last_beat(self, raw: Any) -> dict[str, Any] | None:
        """校验持久化的最后一拍位置；场景或序号失效时返回 None。"""
        if not isinstance(raw, dict):
            return None
        scene_id = raw.get("scene_id")
        round_index = raw.get("round_index")
        beat_index = raw.get("beat_index")
        if not isinstance(scene_id, str) or not scene_id:
            return None
        scene = self._project.scene_map().get(scene_id)
        if scene is None:
            return None
        for value in (round_index, beat_index):
            if isinstance(value, bool) or not isinstance(value, int):
                return None
            if value < 0:
                return None
        if round_index >= len(scene.rounds):
            return None
        if beat_index >= len(scene.rounds[round_index].beats):
            return None
        return {
            "scene_id": scene_id,
            "round_index": round_index,
            "beat_index": beat_index,
        }

    def _save_run_state(self) -> None:
        """把当前故事树游标写入项目目录；无持久化目录时跳过。"""
        if self._run_state_path is None:
            return
        payload = {
            "path": list(self._path),
            "current_node": self._current_node,
            "round_cursor": self._round_cursor,
            "beat_cursor": self._beat_cursor,
            "awaiting_branch": self._awaiting_branch,
            "last_beat": self._last_beat,
            "output_marker": self._output_marker,
        }
        try:
            self._run_state_path.parent.mkdir(parents=True, exist_ok=True)
            self._run_state_path.write_text(
                json.dumps(payload, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
        except OSError:
            pass

    def _clear_run_state(self) -> None:
        """删除故事树游标文件。"""
        if self._run_state_path is None:
            return
        try:
            self._run_state_path.unlink()
        except OSError:
            pass

    def _default_story_state(self) -> None:
        """把游标放到根节点或空树位置，不写文件。"""
        tree = self._project.story_tree
        if tree.nodes:
            self._path = [tree.root_id]
            self._current_node = tree.root_id
        else:
            self._path = []
            self._current_node = ""
        self._round_cursor = 0
        self._beat_cursor = 0
        self._scene_entered = False
        self._awaiting_branch = False
        self._last_beat = None

    def _reset_story_state(self) -> None:
        """把故事树游标恢复到根节点并删除持久化状态。"""
        self._default_story_state()
        self._output_marker = 0
        self._clear_run_state()

    def _normalize_story_state(self) -> None:
        """在树或场景变化后把游标收拢到合法位置。"""
        tree = self._project.story_tree
        if not tree.nodes:
            self._default_story_state()
            return
        nodes = tree.node_map()
        if not self._path and not self._current_node:
            self._default_story_state()
            return
        if self._current_node:
            if self._current_node not in nodes:
                self._default_story_state()
                return
            expected = tree.path_to(self._current_node)
            if expected is None:
                self._default_story_state()
                return
            self._path = expected
            scene = self._project.scene_map().get(
                nodes[self._current_node].scene_id
            )
            if scene is None:
                self._default_story_state()
                return
            if self._round_cursor > len(scene.rounds):
                self._round_cursor = len(scene.rounds)
            if self._round_cursor < len(scene.rounds):
                limit = len(scene.rounds[self._round_cursor].beats)
                if self._beat_cursor > limit:
                    self._beat_cursor = limit
            elif self._beat_cursor:
                self._beat_cursor = 0
            if self._awaiting_branch:
                out_edges = tree.out_edges(self._current_node)
                if len(out_edges) <= 1:
                    self._awaiting_branch = False
                    if out_edges:
                        self._advance_to(out_edges[0].target)
                    else:
                        self._finish_node()
            return
        if self._path:
            if tree.path_to(self._path[-1]) != self._path:
                self._default_story_state()
            return
        self._default_story_state()

    def _advance_to(self, node_id: str) -> None:
        """把游标移动到目标节点，等待下一次运行进入场景。"""
        path = self._project.story_tree.path_to(node_id)
        if path is None:
            self._default_story_state()
            return
        self._path = path
        self._current_node = node_id
        self._round_cursor = 0
        self._beat_cursor = 0
        self._scene_entered = False
        self._awaiting_branch = False

    def _finish_node(self) -> None:
        """标记叶子场景完成；路径保留为已走过的故事线。"""
        self._current_node = ""
        self._round_cursor = 0
        self._beat_cursor = 0
        self._scene_entered = False
        self._awaiting_branch = False

    def _complete_current_node(self) -> None:
        """场景结束后按出边数量推进、等待分支或结束。"""
        out_edges = self._project.story_tree.out_edges(self._current_node)
        if not out_edges:
            self._finish_node()
        elif len(out_edges) == 1:
            self._advance_to(out_edges[0].target)
        else:
            self._awaiting_branch = True

    def _story_payload(self) -> dict[str, Any]:
        """返回 UI 使用的故事树结构、路径、回合与节点状态。"""
        tree = self._project.story_tree
        scene_map = self._project.scene_map()
        node_map = tree.node_map()
        path_set = set(self._path)
        pending = {
            edge.target for edge in tree.out_edges(self._current_node)
        } if self._current_node else set()
        nodes: list[dict[str, Any]] = []
        for node in tree.nodes:
            scene = scene_map.get(node.scene_id)
            if node.id == self._current_node:
                status = (
                    "awaiting"
                    if self._awaiting_branch
                    else "active"
                    if self._scene_entered
                    else "current"
                )
            elif node.id in path_set:
                status = "done"
            elif node.id in pending:
                status = "pending"
            else:
                status = "unreached"
            round_total = len(scene.rounds) if scene is not None else 0
            beat_total = _scene_beat_count(scene)
            item: dict[str, Any] = {
                "id": node.id,
                "scene_id": node.scene_id,
                "act": node.act,
                "chapter": node.chapter,
                "name": scene.name if scene is not None else node.scene_id,
                "note": node.note,
                "status": status,
                "round_total": round_total,
                "beat_total": beat_total,
            }
            if node.id == self._current_node:
                item["round_index"] = self._round_cursor
                item["beat_index"] = _beats_done(
                    scene, self._round_cursor, self._beat_cursor
                )
                item["round_beat_index"] = self._beat_cursor
            elif status == "done":
                item["round_index"] = round_total
                item["beat_index"] = beat_total
                item["round_beat_index"] = 0
            nodes.append(item)
        edges: list[dict[str, Any]] = []
        for edge in tree.edges:
            target = node_map.get(edge.target)
            target_scene = (
                scene_map.get(target.scene_id)
                if target is not None
                else None
            )
            edges.append(
                {
                    "id": edge.id,
                    "source": edge.source,
                    "target": edge.target,
                    "label": edge.label,
                    "data": copy.deepcopy(edge.data),
                    "target_name": (
                        target_scene.name
                        if target_scene is not None
                        else edge.target
                    ),
                }
            )
        current = next(
            (node for node in nodes if node["id"] == self._current_node),
            None,
        )
        branches: list[dict[str, Any]] = []
        if self._awaiting_branch:
            for edge in edges:
                if edge["source"] == self._current_node:
                    branches.append(copy.deepcopy(edge))
        current_scene = (
            scene_map.get(current["scene_id"]) if current else None
        )
        round_total = len(current_scene.rounds) if current_scene else 0
        round_beat_total = 0
        round_label = ""
        if current_scene and self._round_cursor < round_total:
            current_round = current_scene.rounds[self._round_cursor]
            round_beat_total = len(current_round.beats)
            round_label = current_round.label
        return {
            "tree": {
                "root_id": tree.root_id,
                "nodes": nodes,
                "edges": edges,
            },
            "nodes": nodes,
            "edges": edges,
            "path": list(self._path),
            "current_node": self._current_node,
            "current": copy.deepcopy(current),
            "round_cursor": self._round_cursor,
            "round_total": round_total,
            "round_label": round_label,
            "round_beat_total": round_beat_total,
            "round_beat_index": self._beat_cursor,
            "beat_cursor": self._beat_cursor,
            "last_beat": copy.deepcopy(self._last_beat),
            "beats_done": _beats_done(
                current_scene, self._round_cursor, self._beat_cursor
            ),
            "beat_total": (
                _scene_beat_count(current_scene) if current_scene else 0
            ),
            "awaiting_branch": self._awaiting_branch,
            "branches": branches,
            "total": len(nodes),
            "visited": len(self._path),
            "finished": not self._current_node,
            "empty": not nodes,
        }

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
        self._adapter.on_output = self._on_live_output
        self._provider = assembly.provider
        self._session = assembly.session
        self._skills = assembly.skills
        self._context_unsubscribe = self._session.events.on_event(
            ContextBuilt, self._on_context_built
        )
        self._action_unsubscribe = self._session.events.on_event(
            pipeline_events.ActionExecuted, self._on_action_executed
        )

    def _on_context_built(self, event: Any) -> None:
        """缓存每个角色最近一次上下文构建；进程内数据，重启后回退请求记录。"""
        self._context_cache[event.role_id] = {
            **to_jsonable(event),
            "received_at": time.time(),
        }

    def _on_action_executed(self, event: Any) -> None:
        """用动作事件给输出补回合身份；输出端口本身不接收回合参数。"""
        if self._adapter is None:
            return
        step = 0
        action_id = getattr(event, "action_id", "")
        if isinstance(action_id, str):
            _, separator, rest = action_id.partition(":step:")
            if separator:
                value = rest.split(":", 1)[0]
                if value.isdigit():
                    step = int(value)
        self._adapter.annotate_output(
            getattr(event, "handle", None),
            str(getattr(event, "turn_id", "")),
            step,
        )

    async def _stop_unlocked(self) -> None:
        """停止当前会话并先关闭可选技能插件；调用方必须持有 mutation 锁。"""
        session = self._session
        skills = self._skills
        self._skills = None
        unsubscribe = self._context_unsubscribe
        self._context_unsubscribe = None
        action_unsubscribe = self._action_unsubscribe
        self._action_unsubscribe = None
        if unsubscribe is not None:
            unsubscribe()
        if action_unsubscribe is not None:
            action_unsubscribe()
        self._context_cache.clear()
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
            self._reset_story_state()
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
            self._persist_project_unlocked()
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
            if step.verb == "environment":
                raise ValueError("手动输入不支持 environment，请使用事件触发器")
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
        """校验对话步骤与环境节拍引用的角色、事实与模板能力。"""
        if step.verb == "environment":
            if step.event_id not in self._project.event_map():
                raise ValueError(f"事件不存在: {step.event_id}")
            return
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

    def _reveal_facts(self, reveals: tuple[str, ...]) -> None:
        """更新事实台账并记录本次新增持有者。"""
        for fact_id in reveals:
            added = self._ledger.reveal(fact_id)
            if added:
                self._recorder.reveal(fact_id, added)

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
        self._reveal_facts(reveals)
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

    async def _run_event_unlocked(
        self,
        event_id: str,
        *,
        audience: tuple[str, ...] | None = None,
        wait: bool = True,
    ) -> dict[str, Any]:
        """执行一个环境事件；调用方必须持有 mutation 锁。"""
        event = self._project.event_map().get(event_id)
        if event is None:
            raise ValueError(f"事件不存在: {event_id}")
        role_ids = set(self._project.role_map())
        recipients = set(event.audience or audience or role_ids)
        recipients.update(event.patch)
        unknown = sorted(recipients - role_ids)
        if unknown:
            raise ValueError(f"事件收件人不存在: {', '.join(unknown)}")
        if not recipients:
            raise ValueError(f"事件没有收件人: {event_id}")
        resolved = tuple(sorted(recipients))
        session = self._session
        if session is None:
            raise RuntimeError("Studio 会话尚未启动")
        payload = copy.deepcopy(event.data)
        payload.pop("kind", None)
        if event.text:
            payload["text"] = event.text
        run_key = uuid.uuid4().hex
        reply_audience = event.reply_audience or None

        async def invoke() -> tuple[InteractionResult, ...]:
            """按收件人应用补丁并投递感知。"""
            if not event.patch:
                return await session.environment(
                    event.kind,
                    copy.deepcopy(payload),
                    audience=resolved,
                    activation=event.activation,
                    patch=None,
                    source_id=event.source_id,
                    message_role=event.message_role,
                    reply_audience=reply_audience,
                    whisper=event.whisper,
                    max_depth=event.max_depth,
                    speech_activation=event.speech_activation,
                    interrupt=event.interrupt,
                    event_id=run_key,
                    wait=wait,
                )
            results: list[InteractionResult] = []
            for role_id in resolved:
                patch = event.patch.get(role_id)
                results.extend(
                    await session.environment(
                        event.kind,
                        copy.deepcopy(payload),
                        audience=(role_id,),
                        activation=event.activation,
                        patch=copy.deepcopy(patch) if patch else None,
                        source_id=event.source_id,
                        message_role=event.message_role,
                        reply_audience=reply_audience,
                        whisper=event.whisper,
                        max_depth=event.max_depth,
                        speech_activation=event.speech_activation,
                        interrupt=event.interrupt,
                        event_id=f"{run_key}:{role_id}",
                        wait=wait,
                    )
                )
            return tuple(results)

        return await self._capture(
            label=f"event → {event.id}",
            text=event.text or event.name,
            reveals=event.reveals,
            invoke=invoke,
            wait=wait,
        )

    async def run_event(
        self,
        event_id: str,
        *,
        audience: tuple[str, ...] | None = None,
        wait: bool = True,
    ) -> dict[str, Any]:
        """独立触发一个环境事件，不改变故事树游标。"""
        async with self._lock:
            return await self._run_event_unlocked(
                event_id, audience=audience, wait=wait
            )

    def _live_event(self, kind: str, **payload: Any) -> dict[str, Any]:
        """追加一条轻量 live 事件并推进序号。"""
        self._live_seq += 1
        event = {
            "seq": self._live_seq,
            "kind": kind,
            "at": time.time(),
            **payload,
        }
        self._live_events.append(event)
        if len(self._live_events) > 60:
            del self._live_events[:-60]
        return event

    def _live_begin(self, mode: str, node: Any, scene: SceneSpec) -> None:
        """开始一轮 live 流：清空旧事件并记录当前场景上下文。"""
        self._live_active = True
        self._live_events.clear()
        self._live_context = {
            "mode": mode,
            "node_id": node.id,
            "scene_id": scene.id,
            "scene_name": scene.name,
            "round_total": len(scene.rounds),
        }
        self._live_event(
            "started",
            mode=mode,
            node_id=node.id,
            scene_id=scene.id,
            scene_name=scene.name,
        )

    def _live_end(self) -> None:
        """结束 live 流；重复调用无副作用。"""
        if not self._live_active:
            return
        self._live_active = False
        self._live_event("idle")

    def _live_role_name(self, role_id: str) -> str:
        """把角色 id 转成用户可读名称。"""
        role = self._project.role_map().get(role_id)
        return role.name or role.id if role is not None else role_id

    def _live_beat_spec(self, beat: ScriptStep, scene: SceneSpec) -> dict[str, Any]:
        """计算一个节拍的 live 展示标签、参与角色与发言者。"""
        participants = list(scene.participants)
        speaker = ""
        roles: list[str] = []
        if beat.verb == "say":
            speaker = beat.speaker
            roles = list(beat.targets) or participants
            target_text = (
                "、".join(self._live_role_name(item) for item in beat.targets)
                or "全场"
            )
            label = (
                f"{_LIVE_VERB_LABELS['say']} · "
                f"{self._live_role_name(speaker) if speaker else '旁白'} → "
                f"{target_text}"
            )
        elif beat.verb == "environment":
            event = self._project.event_map().get(beat.event_id)
            roles = participants or (list(event.audience) if event else [])
            label = (
                f"{_LIVE_VERB_LABELS['environment']} · "
                f"{(event.name or event.id) if event else beat.event_id}"
            )
        elif beat.verb == "end":
            label = _LIVE_VERB_LABELS["end"]
        else:
            roles = (
                participants
                if beat.target in {"", "all"}
                else [beat.target]
            )
            if beat.verb == "speak" and beat.target not in {"", "all"}:
                speaker = beat.target
            target_text = (
                "全场"
                if beat.target in {"", "all"}
                else self._live_role_name(beat.target)
            )
            label = (
                f"{_LIVE_VERB_LABELS.get(beat.verb, beat.verb)} · "
                f"{target_text}"
            )
        return {"label": label, "roles": roles, "speaker": speaker}

    def _live_beat_start(
        self,
        beat: ScriptStep,
        scene: SceneSpec,
        round_index: int,
        round_label: str,
        beat_index: int,
        beat_total: int,
    ) -> dict[str, Any]:
        """发布节拍开始事件，并返回后续完成事件所需字段。"""
        spec = self._live_beat_spec(beat, scene)
        return self._live_event(
            "beat_started",
            round=round_index,
            round_total=len(scene.rounds),
            round_label=round_label,
            beat=beat_index,
            beat_total=beat_total,
            verb=beat.verb,
            **spec,
        )

    def _live_beat_finish(
        self, event: dict[str, Any], submission: dict[str, Any] | None
    ) -> None:
        """发布节拍完成事件；台词已由输出回调逐条推送。"""
        self._live_event(
            "beat_finished",
            round=event["round"],
            round_total=event["round_total"],
            round_label=event["round_label"],
            beat=event["beat"],
            beat_total=event["beat_total"],
            verb=event["verb"],
            label=event["label"],
            roles=event["roles"],
            speaker=event["speaker"],
            submission=bool(submission),
        )

    def _on_live_output(self, record: OutputRecord) -> None:
        """在输出真正执行时推送一条 live 台词/动作事件。"""
        if not self._live_active:
            return
        text = record.text or ""
        if len(text) > 320:
            text = f"{text[:317]}…"
        self._live_event(
            "output",
            role_id=record.role_id,
            action_type=record.action_type,
            text=text,
            turn_id=record.turn_id,
            step=record.step,
        )

    def _live_round_finished(
        self,
        round_index: int,
        round_label: str,
        executed: int,
        ended: bool,
        reason: str,
    ) -> None:
        """发布回合完成事件，供前端收束当前轮动画。"""
        self._live_event(
            "round_finished",
            round=round_index,
            round_label=round_label,
            executed=executed,
            ended=ended,
            reason=reason,
        )

    async def _run_beat_unlocked(
        self,
        beat: ScriptStep,
        scene: SceneSpec,
        *,
        wait: bool = True,
    ) -> dict[str, Any]:
        """执行场景中的一个节拍；调用方必须持有 mutation 锁。"""
        self._validate_step(beat)
        if beat.verb == "environment":
            return await self._run_event_unlocked(
                beat.event_id,
                audience=scene.participants or None,
                wait=wait,
            )
        return await self._run_step(beat, wait=wait)

    async def run_scene(
        self, scene_id: str, *, wait: bool = True
    ) -> list[dict[str, Any]]:
        """按顺序执行一个场景的全部节拍；不改变故事树游标。"""
        async with self._lock:
            scene = self._project.scene_map().get(scene_id)
            if scene is None:
                raise ValueError(f"场景不存在: {scene_id}")
            beats = [
                beat
                for round_item in scene.rounds
                for beat in round_item.beats
            ]
            if not beats:
                raise ValueError(f"场景没有节拍: {scene_id}")
            self._reveal_facts(scene.reveals)
            results: list[dict[str, Any]] = []
            for beat in beats:
                if beat.verb == "end":
                    break
                results.append(
                    await self._run_beat_unlocked(beat, scene, wait=wait)
                )
            return results

    async def run_scene_beat(
        self,
        scene_id: str,
        round_index: int,
        beat_index: int,
        *,
        wait: bool = True,
    ) -> dict[str, Any]:
        """执行场景中的单个节拍；不改变故事树游标。"""
        for value, label in (
            (round_index, "回合序号"),
            (beat_index, "节拍序号"),
        ):
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"{label}必须是整数")
        async with self._lock:
            scene = self._project.scene_map().get(scene_id)
            if scene is None:
                raise ValueError(f"场景不存在: {scene_id}")
            _check_index(round_index, len(scene.rounds), "回合序号")
            round_item = scene.rounds[round_index]
            _check_index(beat_index, len(round_item.beats), "节拍序号")
            beat = round_item.beats[beat_index]
            if beat.verb == "end":
                return {
                    "submission": None,
                    "results": [],
                    "events": [],
                    "round": self._round_payload(
                        round_index, round_item, 0
                    ),
                    "ended": True,
                    "end_reason": "end_marker",
                }
            return await self._run_beat_unlocked(beat, scene, wait=wait)

    async def run_story_step(self) -> dict[str, Any]:
        """推进最小一步：只执行当前回合的下一个节拍。

        进入场景时先揭示事实；回合结束后检查结束时刻与自动条件，再按
        出边数量推进、等待分支或结束。等待分支时本方法拒绝运行。
        """
        async with self._lock:
            self._normalize_story_state()
            tree = self._project.story_tree
            if not tree.nodes:
                raise ValueError("故事树为空")
            if self._awaiting_branch:
                raise ValueError("场景已结束，请先选择分支")
            if not self._current_node:
                raise ValueError("故事树已经推进到末尾")
            node = tree.node_map()[self._current_node]
            scene = self._project.scene_map()[node.scene_id]
            self._live_begin("story_step", node, scene)
            try:
                if not self._scene_entered:
                    self._enter_scene(scene)
                    if not scene.rounds:
                        self._complete_current_node()
                        self._save_run_state()
                        return self._stored_story_payload("exhausted")
                while True:
                    if self._round_cursor >= len(scene.rounds):
                        self._complete_current_node()
                        self._save_run_state()
                        return self._stored_story_payload("exhausted")
                    round_index = self._round_cursor
                    round_item = scene.rounds[round_index]
                    if self._beat_cursor >= len(round_item.beats):
                        ended, reason = self._finalize_round(scene)
                        self._save_run_state()
                        if ended:
                            return self._stored_story_payload(reason)
                        continue
                    beat = round_item.beats[self._beat_cursor]
                    if beat.verb == "end":
                        live_event = self._live_beat_start(
                            beat,
                            scene,
                            round_index,
                            round_item.label,
                            self._beat_cursor,
                            len(round_item.beats),
                        )
                        self._beat_cursor += 1
                        ended, reason = self._finalize_round(
                            scene, end_marker=True
                        )
                        self._live_beat_finish(live_event, None)
                        self._live_round_finished(
                            round_index, round_item.label, 1, ended, reason
                        )
                        self._save_run_state()
                        return {
                            "submission": None,
                            "results": [],
                            "events": [],
                            "round": self._round_payload(
                                round_index, round_item, 1
                            ),
                            "ended": ended,
                            "end_reason": reason,
                            "story_state": self._story_payload(),
                        }
                    live_event = self._live_beat_start(
                        beat,
                        scene,
                        round_index,
                        round_item.label,
                        self._beat_cursor,
                        len(round_item.beats),
                    )
                    result = await self._run_beat_unlocked(
                        beat, scene, wait=True
                    )
                    self._live_beat_finish(
                        live_event, result.get("submission")
                    )
                    self._mark_last_beat(
                        scene, round_index, self._beat_cursor
                    )
                    self._beat_cursor += 1
                    ended = False
                    reason = ""
                    if self._beat_cursor >= len(round_item.beats):
                        ended, reason = self._finalize_round(scene)
                        self._live_round_finished(
                            round_index, round_item.label, 1, ended, reason
                        )
                    self._save_run_state()
                    result["round"] = self._round_payload(
                        round_index, round_item, 1
                    )
                    result["ended"] = ended
                    result["end_reason"] = reason
                    result["story_state"] = self._story_payload()
                    return result
            finally:
                self._live_end()

    async def advance_round(self) -> dict[str, Any]:
        """执行当前回合的剩余节拍，然后结算本轮并推进到下一回合。

        一轮内仍按节拍顺序执行，每个节拍独立提交并在其后等待世界结算；
        轮末检查结束时刻与自动条件。若所有回合耗尽，则按普通场景完成。
        """
        async with self._lock:
            self._normalize_story_state()
            tree = self._project.story_tree
            if not tree.nodes:
                raise ValueError("故事树为空")
            if self._awaiting_branch:
                raise ValueError("场景已结束，请先选择分支")
            if not self._current_node:
                raise ValueError("故事树已经推进到末尾")
            node = tree.node_map()[self._current_node]
            scene = self._project.scene_map()[node.scene_id]
            self._live_begin("advance_round", node, scene)
            try:
                if not self._scene_entered:
                    self._enter_scene(scene)
                    if not scene.rounds:
                        self._complete_current_node()
                        self._save_run_state()
                        return self._stored_story_payload("exhausted")

                output_start = (
                    len(self._adapter.outputs) if self._adapter else 0
                )
                change_start = self._recorder.change_total
                holders_before = {
                    fact.id: set(self._ledger.holders(fact.id))
                    for fact in self._project.facts
                }
                submissions: list[dict[str, Any]] = []
                results: list[dict[str, Any]] = []
                events: list[dict[str, Any]] = []
                round_index: int | None = None
                round_item = None
                executed = 0
                ended = False
                reason = ""

                while True:
                    if self._round_cursor >= len(scene.rounds):
                        self._complete_current_node()
                        ended, reason = True, "exhausted"
                        break
                    round_index = self._round_cursor
                    round_item = scene.rounds[round_index]
                    if self._beat_cursor >= len(round_item.beats):
                        ended, reason = self._finalize_round(scene)
                        if ended:
                            break
                        continue
                    end_marker = False
                    while self._beat_cursor < len(round_item.beats):
                        beat = round_item.beats[self._beat_cursor]
                        if beat.verb == "end":
                            live_event = self._live_beat_start(
                                beat,
                                scene,
                                round_index,
                                round_item.label,
                                self._beat_cursor,
                                len(round_item.beats),
                            )
                            self._beat_cursor += 1
                            executed += 1
                            end_marker = True
                            self._live_beat_finish(live_event, None)
                            break
                        live_event = self._live_beat_start(
                            beat,
                            scene,
                            round_index,
                            round_item.label,
                            self._beat_cursor,
                            len(round_item.beats),
                        )
                        result = await self._run_beat_unlocked(
                            beat, scene, wait=True
                        )
                        self._live_beat_finish(
                            live_event, result.get("submission")
                        )
                        self._mark_last_beat(
                            scene, round_index, self._beat_cursor
                        )
                        executed += 1
                        self._beat_cursor += 1
                        submission = result.get("submission")
                        if submission:
                            submissions.append(submission)
                        results.extend(result.get("results") or [])
                        events.extend(result.get("events") or [])
                        self._save_run_state()
                    ended, reason = self._finalize_round(
                        scene, end_marker=end_marker
                    )
                    self._live_round_finished(
                        round_index,
                        round_item.label,
                        executed,
                        ended,
                        reason,
                    )
                    break
                self._save_run_state()

                outputs = (
                    [
                        output.to_dict()
                        for output in self._adapter.outputs[output_start:]
                    ]
                    if self._adapter is not None
                    else []
                )
                changes = list(self._recorder.changes)
                added = self._recorder.change_total - change_start
                new_changes = [
                    change.to_dict()
                    for change in (changes[-added:] if added > 0 else [])
                ]
                facts: list[dict[str, Any]] = []
                for fact in self._project.facts:
                    now = set(self._ledger.holders(fact.id))
                    newly = sorted(now - holders_before[fact.id])
                    if newly:
                        facts.append({"id": fact.id, "added": newly})
                return {
                    "round": (
                        self._round_payload(
                            round_index, round_item, executed
                        )
                        if round_item is not None
                        else None
                    ),
                    "submissions": submissions,
                    "results": results,
                    "events": events,
                    "outputs": outputs,
                    "changes": new_changes,
                    "facts": facts,
                    "ended": ended,
                    "end_reason": reason,
                    "story_state": self._story_payload(),
                }
            finally:
                self._live_end()

    def _mark_last_beat(
        self, scene: SceneSpec, round_index: int, beat_index: int
    ) -> None:
        """记录最近一次在故事流程中真正执行的节拍，供完成后重跑。"""
        self._last_beat = {
            "scene_id": scene.id,
            "round_index": round_index,
            "beat_index": beat_index,
        }

    def _enter_scene(self, scene: SceneSpec) -> None:
        """标记进入场景并揭示场景级事实。"""
        self._scene_entered = True
        self._reveal_facts(scene.reveals)

    def _end_conditions_met(self, scene: SceneSpec) -> bool:
        """检查场景自动结束条件；空条件不主动结束。"""
        if not scene.end_when:
            return False
        for condition in scene.end_when:
            holders = set(self._ledger.holders(condition.fact_id))
            if condition.role_id:
                if condition.role_id not in holders:
                    return False
            elif not holders:
                return False
        return True

    def _finalize_round(
        self, scene: SceneSpec, *, end_marker: bool = False
    ) -> tuple[bool, str]:
        """结算当前回合，返回是否结束场景及原因。"""
        if end_marker:
            self._complete_current_node()
            return True, "end_marker"
        if self._end_conditions_met(scene):
            self._complete_current_node()
            return True, "conditions"
        self._round_cursor += 1
        self._beat_cursor = 0
        if self._round_cursor >= len(scene.rounds):
            self._complete_current_node()
            return True, "exhausted"
        return False, ""

    @staticmethod
    def _round_payload(
        index: int, round_item: Any, executed: int
    ) -> dict[str, Any]:
        """返回一轮的 UI 摘要。"""
        return {
            "index": index,
            "label": round_item.label,
            "beats": executed,
            "total_beats": len(round_item.beats),
        }

    def _stored_story_payload(self, reason: str = "") -> dict[str, Any]:
        """返回没有执行节拍的一步结果，例如空场景或自动结束。"""
        return {
            "submission": None,
            "results": [],
            "events": [],
            "round": None,
            "ended": bool(reason),
            "end_reason": reason,
            "story_state": self._story_payload(),
        }

    async def choose_branch(self, edge_id: str) -> dict[str, Any]:
        """在等待分支时选择一条出边并移动游标。"""
        if not isinstance(edge_id, str) or not edge_id:
            raise ValueError("分支 id 必须是非空字符串")
        async with self._lock:
            self._normalize_story_state()
            if not self._awaiting_branch:
                raise ValueError("当前没有等待选择的分支")
            edge = self._project.story_tree.edge_map().get(edge_id)
            if edge is None or edge.source != self._current_node:
                raise ValueError(f"分支不存在或不属于当前节点: {edge_id}")
            self._advance_to(edge.target)
            self._save_run_state()
            return self._story_payload()

    async def seek_node(
        self,
        node_id: str,
        round_cursor: int = 0,
        beat_cursor: int = 0,
    ) -> dict[str, Any]:
        """把游标移动到指定节点、回合与节拍位置，不执行内容。"""
        if not isinstance(node_id, str) or not node_id:
            raise ValueError("故事节点 id 必须是非空字符串")
        for value, label in (
            (round_cursor, "回合序号"),
            (beat_cursor, "节拍序号"),
        ):
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"{label}必须是整数")
        async with self._lock:
            nodes = self._project.story_tree.node_map()
            node = nodes.get(node_id)
            if node is None:
                raise ValueError(f"故事节点不存在: {node_id}")
            scene = self._project.scene_map().get(node.scene_id)
            if scene is None:
                raise ValueError(f"故事节点引用了未知场景: {node.scene_id}")
            if round_cursor < 0 or round_cursor > len(scene.rounds):
                raise ValueError(f"回合序号越界: {round_cursor}")
            if round_cursor < len(scene.rounds):
                limit = len(scene.rounds[round_cursor].beats)
                if beat_cursor < 0 or beat_cursor > limit:
                    raise ValueError(f"节拍序号越界: {beat_cursor}")
            elif beat_cursor:
                raise ValueError("回合已耗尽时节拍序号必须为 0")
            path = self._project.story_tree.path_to(node_id)
            if path is None:
                raise ValueError(f"故事节点不可达: {node_id}")
            self._path = path
            self._current_node = node_id
            self._round_cursor = round_cursor
            self._beat_cursor = beat_cursor
            self._scene_entered = round_cursor > 0 or beat_cursor > 0
            self._awaiting_branch = False
            self._last_beat = None
            self._save_run_state()
            return self._story_payload()

    async def reset_story(self) -> dict[str, Any]:
        """把故事树游标恢复到根节点，不重置世界与记录。

        已有输出会转为历史记录；快照的 `outputs_marker` 标记新的“本次试玩”
        起点，避免回到开头后新旧输出混在一起。
        """
        async with self._lock:
            self._output_marker = (
                len(self._adapter.outputs) if self._adapter is not None else 0
            )
            self._default_story_state()
            self._save_run_state()
            return self._story_payload()

    async def update_project(self, updates: dict[str, Any]) -> None:
        """更新项目元数据；模式、世界观、策略或模型变化时重建会话。"""
        allowed = {
            "name",
            "description",
            "mode",
            "lore",
            "profile",
            "provider",
            "state",
            "role_views",
        }
        unknown = set(updates) - allowed
        if unknown:
            raise ValueError(
                "不支持的项目字段: " + ", ".join(sorted(unknown))
            )
        payload = self._project.to_dict()
        payload.update(copy.deepcopy(updates))
        project = StudioProject.from_dict(payload)
        async with self._lock:
            restart = bool({"mode", "lore", "profile", "provider"} & set(updates))
            if not restart:
                self._project = project
                if self._adapter is not None and (
                    {"state", "role_views"} & set(updates)
                ):
                    self._adapter.state = copy.deepcopy(project.state)
                    self._adapter.role_views = copy.deepcopy(
                        project.role_views
                    )
                self._persist_project_unlocked()
                return
            await self._stop_unlocked()
            previous = (
                self._adapter.export_state()
                if self._adapter is not None
                else None
            )
            self._profile = get_profile(project.profile)
            self._project = project
            self._persist_project_unlocked()
            await self._start_unlocked(previous_state=previous)

    async def role_history(
        self, role_id: str, limit: int | None = 100
    ) -> list[dict[str, Any]]:
        """返回角色历史快照，供调试面板读取。"""
        async with self._lock:
            if self._session is None:
                raise RuntimeError("Studio 会话尚未启动")
            entries = self._session.get_role_history(role_id, limit)
            return [to_jsonable(entry) for entry in entries or ()]

    async def role_records(self, role_id: str) -> list[dict[str, Any]]:
        """返回角色权威记录流，供调试面板读取。"""
        async with self._lock:
            if self._session is None:
                raise RuntimeError("Studio 会话尚未启动")
            return [
                to_jsonable(record)
                for record in self._session.get_role_records(role_id)
            ]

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
            self._persist_project_unlocked()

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
            self._persist_project_unlocked()

    async def delete_role(self, role_id: str) -> None:
        """删除未被引用的角色；仍被通道/事实/事件/场景引用时明确拒绝。"""
        async with self._lock:
            roles = self._project.role_map()
            if role_id not in roles:
                raise ValueError(f"角色不存在: {role_id}")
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
            for event in self._project.events:
                if role_id in event.audience:
                    references.append(f"事件 {event.id}.audience")
                if role_id in event.reply_audience:
                    references.append(f"事件 {event.id}.reply_audience")
                if role_id in event.patch:
                    references.append(f"事件 {event.id}.patch")
            for scene in self._project.scenes:
                if role_id in scene.participants:
                    references.append(f"场景 {scene.id}.participants")
                for round_index, round_item in enumerate(
                    scene.rounds, start=1
                ):
                    for beat_index, beat in enumerate(
                        round_item.beats, start=1
                    ):
                        if beat.verb in {"environment", "end"}:
                            continue
                        label = (
                            f"场景 {scene.id}.rounds[{round_index}]"
                            f".beats[{beat_index}]"
                        )
                        if beat.target == role_id:
                            references.append(f"{label}.target")
                        if beat.speaker == role_id:
                            references.append(f"{label}.speaker")
                        if role_id in beat.targets:
                            references.append(f"{label}.targets")
                        if role_id in beat.audience:
                            references.append(f"{label}.audience")
                for condition in scene.end_when:
                    if condition.role_id == role_id:
                        references.append(f"场景 {scene.id}.end_when")
            if references:
                shown = "；".join(references[:8])
                more = "…" if len(references) > 8 else ""
                raise ValueError(f"角色仍被引用，请先解除: {shown}{more}")
            payload = self._project.to_dict()
            payload["roles"] = [
                item for item in payload["roles"] if item.get("id") != role_id
            ]
            payload["role_views"].pop(role_id, None)
            payload["stage"]["nodes"] = [
                item
                for item in payload["stage"]["nodes"]
                if item.get("role_id") != role_id
            ]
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
            self._persist_project_unlocked()

    async def save_event(self, event: dict[str, Any]) -> None:
        """新增或覆盖一个环境事件。"""
        if not isinstance(event, dict):
            raise ValueError("event 必须是对象")
        async with self._lock:
            payload = self._project.to_dict()
            events = payload["events"]
            event_id = event.get("id")
            for index, item in enumerate(events):
                if item.get("id") == event_id:
                    events[index] = copy.deepcopy(event)
                    break
            else:
                events.append(copy.deepcopy(event))
            self._project = StudioProject.from_dict(payload)
            self._normalize_story_state()
            self._save_run_state()
            self._persist_project_unlocked()

    async def delete_event(self, event_id: str) -> None:
        """删除一个未被场景节拍引用的环境事件。"""
        async with self._lock:
            if event_id not in self._project.event_map():
                raise ValueError(f"事件不存在: {event_id}")
            references: list[str] = []
            for scene in self._project.scenes:
                for round_index, round_item in enumerate(
                    scene.rounds, start=1
                ):
                    for beat_index, beat in enumerate(
                        round_item.beats, start=1
                    ):
                        if (
                            beat.verb == "environment"
                            and beat.event_id == event_id
                        ):
                            references.append(
                                f"场景 {scene.id}.rounds[{round_index}]"
                                f".beats[{beat_index}]"
                            )
            if references:
                raise ValueError(
                    "事件仍被引用，请先解除: " + "；".join(references[:8])
                )
            payload = self._project.to_dict()
            payload["events"] = [
                item for item in payload["events"] if item.get("id") != event_id
            ]
            self._project = StudioProject.from_dict(payload)
            self._normalize_story_state()
            self._save_run_state()
            self._persist_project_unlocked()

    async def save_scene(self, scene: dict[str, Any]) -> None:
        """新增或覆盖一个场景及其节拍。"""
        if not isinstance(scene, dict):
            raise ValueError("scene 必须是对象")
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
            self._normalize_story_state()
            self._save_run_state()
            self._persist_project_unlocked()

    async def delete_scene(self, scene_id: str) -> None:
        """删除一个未被故事树节点引用的场景。"""
        async with self._lock:
            if scene_id not in self._project.scene_map():
                raise ValueError(f"场景不存在: {scene_id}")
            references = [
                f"故事节点 {node.id}"
                for node in self._project.story_tree.nodes
                if node.scene_id == scene_id
            ]
            if references:
                raise ValueError(
                    "场景仍被引用，请先解除: " + "；".join(references[:8])
                )
            payload = self._project.to_dict()
            payload["scenes"] = [
                item for item in payload["scenes"] if item.get("id") != scene_id
            ]
            self._project = StudioProject.from_dict(payload)
            self._normalize_story_state()
            self._save_run_state()
            self._persist_project_unlocked()

    async def save_story_tree(self, tree: dict[str, Any]) -> None:
        """整体替换故事树（根、节点与边）。"""
        if not isinstance(tree, dict):
            raise ValueError("story_tree 必须是对象")
        async with self._lock:
            payload = self._project.to_dict()
            payload["story_tree"] = copy.deepcopy(tree)
            self._project = StudioProject.from_dict(payload)
            self._normalize_story_state()
            self._save_run_state()
            self._persist_project_unlocked()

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
            self._persist_project_unlocked()

    async def delete_fact(self, fact_id: str) -> None:
        """删除一条事实；仍被事件或场景节拍引用时拒绝。"""
        async with self._lock:
            if fact_id not in self._project.fact_map():
                raise ValueError(f"事实不存在: {fact_id}")
            references: list[str] = []
            for event in self._project.events:
                if fact_id in event.reveals:
                    references.append(f"事件 {event.id}.reveals")
            for scene in self._project.scenes:
                if fact_id in scene.reveals:
                    references.append(f"场景 {scene.id}.reveals")
                if any(
                    condition.fact_id == fact_id
                    for condition in scene.end_when
                ):
                    references.append(f"场景 {scene.id}.end_when")
                for round_index, round_item in enumerate(
                    scene.rounds, start=1
                ):
                    for beat_index, beat in enumerate(
                        round_item.beats, start=1
                    ):
                        if fact_id in beat.reveals:
                            references.append(
                                f"场景 {scene.id}.rounds[{round_index}]"
                                f".beats[{beat_index}].reveals"
                            )
            if references:
                raise ValueError(
                    "事实仍被引用，请先解除: " + "；".join(references[:8])
                )
            payload = self._project.to_dict()
            payload["facts"] = [
                item for item in payload["facts"] if item.get("id") != fact_id
            ]
            self._project = StudioProject.from_dict(payload)
            self._ledger.remove(fact_id)
            self._persist_project_unlocked()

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
            self._persist_project_unlocked()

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
            self._persist_project_unlocked()

    async def apply_channel_matrix(self, entries: list[dict[str, Any]]) -> None:
        """用一组期望通道整体替换当前通道，并同步活边。

        矩阵只提交“存在的边”；未提交的边会被删除，已有边的配置保持不变。
        先完成全部校验再触碰运行中的边，避免非法矩阵改到一半。
        """
        if not isinstance(entries, list):
            raise ValueError("channels 必须是数组")
        async with self._lock:
            role_ids = set(self._project.role_map())
            current = {
                (channel.source, channel.target): channel.config
                for channel in self._project.channels
            }
            desired: dict[tuple[str, str], dict[str, Any]] = {}
            for entry in entries:
                if not isinstance(entry, dict):
                    raise ValueError("通道条目必须是对象")
                source = entry.get("source")
                target = entry.get("target")
                if not isinstance(source, str) or not source:
                    raise ValueError("channel.source 必须是非空字符串")
                if not isinstance(target, str) or not target:
                    raise ValueError("channel.target 必须是非空字符串")
                if source == target:
                    raise ValueError("通道不能连接角色到自身")
                if source not in role_ids or target not in role_ids:
                    raise ValueError(f"通道引用了未知角色: {source} -> {target}")
                pair = (source, target)
                if pair in desired:
                    raise ValueError(f"重复的通道: {source} -> {target}")
                desired[pair] = {
                    key: copy.deepcopy(value)
                    for key, value in entry.items()
                    if key not in {"source", "target"}
                }
            payload = self._project.to_dict()
            payload["channels"] = [
                {"source": source, "target": target, **config}
                for (source, target), config in desired.items()
            ]
            project = StudioProject.from_dict(payload)
            if self._session is not None:
                for source, target in current:
                    if (source, target) not in desired:
                        await self._session.update_edge(source, target, None)
                for (source, target), config in desired.items():
                    if current.get((source, target)) != config:
                        await self._session.update_edge(
                            source, target, copy.deepcopy(config)
                        )
            self._project = project
            self._persist_project_unlocked()

    async def save_stage(self, updates: dict[str, Any]) -> None:
        """保存舞台背景或整体替换角色站位；位置使用百分比坐标。"""
        if not isinstance(updates, dict):
            raise ValueError("stage 必须是对象")
        unknown = set(updates) - {"background", "nodes"}
        if unknown:
            raise ValueError(
                "不支持的舞台字段: " + ", ".join(sorted(unknown))
            )
        async with self._lock:
            payload = self._project.to_dict()
            stage = payload["stage"]
            if "background" in updates:
                stage["background"] = updates["background"]
            if "nodes" in updates:
                nodes = updates["nodes"]
                if not isinstance(nodes, dict):
                    raise ValueError("stage.nodes 必须是角色到坐标的对象")
                stage["nodes"] = []
                for role_id, position in nodes.items():
                    if not isinstance(position, dict):
                        raise ValueError(
                            f"stage.nodes.{role_id} 必须是坐标对象"
                        )
                    stage["nodes"].append(
                        {
                            "role_id": role_id,
                            "x": position.get("x"),
                            "y": position.get("y"),
                        }
                    )
            project = StudioProject.from_dict(payload)
            self._project = project
            self._persist_project_unlocked()

    def _persist_project_unlocked(self) -> None:
        """标记并自动写入项目文件；写失败时保留脏标记供调用方重试。

        Studio 只有一种保存语义：编辑器应用修改即写入项目文件。显式
        `save()` 仍保留给脚本与 Ctrl+S，但不再是必须步骤。内置示例默认关闭
        自动保存，避免直接打开示例试玩时改写仓库文件。
        """
        self._dirty = True
        if not self._autosave or self._project_path is None:
            return
        save_project(self._project, self._project_path)
        self._dirty = False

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

    async def inspect(self) -> dict[str, Any]:
        """返回 pipeline 的稳定只读观察快照。"""
        async with self._lock:
            return self._inspection_payload()

    def _inspection_payload(self) -> dict[str, Any]:
        """读取当前会话的观察合同；未启动时返回空结构。"""
        if self._session is None:
            return {}
        return self._session.inspect().to_dict()

    def revision(self) -> str:
        """返回项目、运行状态与记录水位的稳定短哈希。"""
        raw = json.dumps(
            {
                "record_seq": self._store.latest_seq,
                "dirty": self._dirty,
                "running": self.running,
                "profile": self._profile.name,
                "project": self._project.to_dict(),
                "story_state": self._story_payload(),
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
            "autosave": self._autosave,
            "project_path": (
                str(self._project_path)
                if self._project_path is not None
                else ""
            ),
            "migration": {
                "migrated": self._migration_backup is not None,
                "backup_path": (
                    str(self._migration_backup)
                    if self._migration_backup is not None
                    else ""
                ),
            },
            "profile": {
                "name": self._profile.name,
                "label": self._profile.label,
                "description": self._profile.description,
                "preset": self._profile.preset,
                "speech_only": self._profile.speech_only,
                "catalog": profile_catalog(),
            },
            "running": self.running,
            "provider_env": {
                "base_url": bool(os.environ.get("NPC_LLM_BASE_URL")),
                "api_key": bool(os.environ.get("NPC_LLM_API_KEY")),
                "model": bool(os.environ.get("NPC_LLM_MODEL")),
            },
            "session": session_snapshot,
            "world": (
                self._adapter.export_state()
                if self._adapter is not None
                else {
                    "state": copy.deepcopy(self._project.state),
                    "role_views": copy.deepcopy(self._project.role_views),
                }
            ),
            "inspection": self._inspection_payload(),
            "contexts": copy.deepcopy(self._context_cache),
            "outputs": [
                output.to_dict() for output in outputs[-_OUTPUT_WINDOW:]
            ],
            "outputs_total": len(outputs),
            "outputs_marker": min(self._output_marker, len(outputs)),
            "submissions": [
                item.to_dict() for item in submissions[-_SUBMISSION_WINDOW:]
            ],
            "submissions_total": submission_total,
            "changes": [
                item.to_dict() for item in self._recorder.changes
            ],
            "changes_total": self._recorder.change_total,
            "script_verbs": list(SCRIPT_VERBS),
            "beat_verbs": list(BEAT_VERBS),
            "story_state": self._story_payload(),
            "live": self.live_payload(),
            "trace": events,
            "trace_total": event_window_total,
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
        if needs_migration(project_data):
            from studio.migrate import migrate_project_data

            project_data = migrate_project_data(project_data)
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
            self._reset_story_state()
            self._apply_run_state(state.get("story"))
            self._save_run_state()
            self._persist_project_unlocked()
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
                "story": {
                    "path": list(self._path),
                    "current_node": self._current_node,
                    "round_cursor": self._round_cursor,
                    "beat_cursor": self._beat_cursor,
                    "awaiting_branch": self._awaiting_branch,
                    "last_beat": copy.deepcopy(self._last_beat),
                    "output_marker": self._output_marker,
                },
            }


def open_runtime(path: str | Path, *, save_dir: str | Path | None = None) -> StudioRuntime:
    """加载项目目录或项目文件并创建尚未启动的 Studio 运行时。"""
    source = Path(path)
    project_dir = source if source.is_dir() else None
    project_path = source / "project.json" if project_dir is not None else source
    examples_root = Path(__file__).resolve().parent / "examples"
    autosave = not project_path.resolve().is_relative_to(examples_root)
    return StudioRuntime(
        load_project(project_path, migrate_legacy=autosave),
        project_path=project_path,
        project_dir=project_dir,
        save_dir=save_dir,
        autosave=autosave,
    )
