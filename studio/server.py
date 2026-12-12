"""Studio 本地 HTTP 服务与网页工作台 API。

服务持有工作区与一个活动项目；ThreadingHTTPServer 只处理线程侧 IO，所有
协程通过 run_coroutine_threadsafe 回到同一个事件循环串行执行。请求体有大小
限制，静态资源只从白名单目录读取。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from studio import __version__ as STUDIO_VERSION
from studio.engine import StudioRuntime, open_runtime
from studio.project import SCRIPT_VERBS
from studio.workspace import StudioWorkspace

_MAX_BODY_BYTES = 1_048_576
_WEB_ROOT = Path(__file__).resolve().parent / "web"
_DEFAULT_WORKSPACE = Path(__file__).resolve().parent / "projects"


def _consume_task_result(task: asyncio.Task) -> None:
    """读取后台任务异常，避免取消等待后出现未取回异常告警。"""
    if task.cancelled():
        return
    try:
        task.exception()
    except Exception:
        pass


async def _protected(coroutine: Any) -> Any:
    """用 shield 保护写操作：HTTP 超时只取消等待，不中止会话变更。"""
    task = asyncio.ensure_future(coroutine)
    task.add_done_callback(_consume_task_result)
    return await asyncio.shield(task)


def _string_list(value: Any, label: str) -> tuple[str, ...]:
    """要求值是字符串数组。"""
    if not isinstance(value, list) or not all(
        isinstance(item, str) for item in value
    ):
        raise ValueError(f"{label} 必须是字符串数组")
    return tuple(value)


def _bool(value: Any, label: str) -> bool:
    """要求值是布尔。"""
    if not isinstance(value, bool):
        raise ValueError(f"{label} 必须是布尔值")
    return value


class StudioService:
    """把工作区、活动项目与 Studio 运行时能力收敛为网页 API 服务。"""

    def __init__(
        self,
        *,
        workspace_root: str | Path | None = None,
        project_path: str | Path | None = None,
        save_dir: str | Path | None = None,
    ) -> None:
        """绑定工作区；给定项目路径时直接打开该项目。"""
        self._workspace = StudioWorkspace(workspace_root or _DEFAULT_WORKSPACE)
        self._workspace.ensure()
        self._runtime: StudioRuntime | None = None
        self._active_id = ""
        self._started_at = time.time()
        if project_path is not None:
            source = Path(project_path)
            self._runtime = open_runtime(source, save_dir=save_dir)
            self._active_id = source.name if source.is_dir() else source.stem

    @property
    def workspace(self) -> StudioWorkspace:
        """返回项目工作区。"""
        return self._workspace

    async def start(self) -> None:
        """启动当前活动项目的会话；没有活动项目时保持首页。"""
        if self._runtime is not None:
            await self._runtime.start()

    async def close(self) -> None:
        """停止活动项目并关闭其记录存储。"""
        runtime = self._runtime
        self._runtime = None
        self._active_id = ""
        if runtime is not None:
            await runtime.close()

    def home(self) -> dict[str, Any]:
        """返回项目首页数据。"""
        return {
            "active": self._runtime is not None,
            "active_project": self._active_id or None,
            "workspace_root": str(self._workspace.root),
            "studio": {
                "version": STUDIO_VERSION,
                "started_at": self._started_at,
                "workspace_root": str(self._workspace.root),
            },
            "projects": [entry.to_dict() for entry in self._workspace.list()],
            "examples": [entry.to_dict() for entry in self._workspace.examples()],
        }

    async def snapshot(self) -> dict[str, Any]:
        """返回活动项目快照，或项目首页数据。"""
        runtime = self._runtime
        if runtime is None:
            return self.home()
        data = await runtime.snapshot_locked()
        data["active"] = True
        data["active_project"] = self._active_id
        data["workspace"] = self.home()
        return data

    async def revision(self) -> str:
        """返回 SSE 使用的轻量修订号。"""
        runtime = self._runtime
        if runtime is None:
            raw = json.dumps(self.home(), ensure_ascii=False, sort_keys=True, default=str)
        else:
            raw = json.dumps(
                {
                    "active": self._active_id,
                    "runtime": await runtime.revision_locked(),
                    "workspace": self.home(),
                },
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            )
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]

    async def live(self) -> dict[str, Any]:
        """返回不占 mutation 锁的 live 事件流。"""
        runtime = self._runtime
        return runtime.live_payload() if runtime is not None else {}

    async def watch(self) -> dict[str, Any]:
        """返回 SSE 一帧：live 事件流与（非运行中时的）完整修订号。"""
        runtime = self._runtime
        if runtime is None:
            return {"live": {}, "revision": await self.revision()}
        live = runtime.live_payload()
        if runtime.busy or live.get("active"):
            return {"live": live, "revision": ""}
        return {"live": live, "revision": await self.revision()}

    async def preview_project_id(self, data: dict[str, Any]) -> dict[str, Any]:
        """返回新建项目会使用的目录 id，不创建目录。"""
        name = data.get("name")
        if not isinstance(name, str):
            raise ValueError("name 必须是字符串")
        project_id = data.get("project_id", "")
        if not isinstance(project_id, str):
            raise ValueError("project_id 必须是字符串")
        source = data.get("source_project_id", "")
        if not isinstance(source, str):
            raise ValueError("source_project_id 必须是字符串")
        return self._workspace.preview_id(
            name,
            project_id=project_id,
            source_project_id=source,
        )

    async def create_project(self, data: dict[str, Any]) -> dict[str, Any]:
        """在工作区创建并打开一个新项目。"""
        name = data.get("name")
        if not isinstance(name, str):
            raise ValueError("name 必须是字符串")
        entry = self._workspace.create(
            name,
            project_id=str(data.get("project_id", "")),
            template=str(data.get("template", "blank")),
            mode=data.get("mode"),
            profile=data.get("profile"),
        )
        await self._open_entry(entry.id)
        return await self.snapshot()

    async def copy_example(self, data: dict[str, Any]) -> dict[str, Any]:
        """把内置示例复制为工作区项目并打开。"""
        entry = self._workspace.copy_example(
            str(data.get("example_id", "")),
            name=str(data.get("name", "")),
            project_id=str(data.get("project_id", "")),
        )
        await self._open_entry(entry.id)
        return await self.snapshot()

    async def duplicate_project(self, data: dict[str, Any]) -> dict[str, Any]:
        """复制项目定义到工作区；运行记录不复制。"""
        entry = self._workspace.duplicate(
            str(data.get("project_id", "")),
            name=str(data.get("name", "")),
            new_project_id=str(data.get("new_project_id", "")),
        )
        result = self.home()
        result["created_project"] = entry.to_dict()
        return result

    async def delete_project(self, data: dict[str, Any]) -> dict[str, Any]:
        """删除工作区项目；删除活动项目前先关闭运行时。"""
        project_id = str(data.get("project_id", ""))
        if self._active_id == project_id:
            await self.close()
        self._workspace.delete(project_id)
        return self.home()

    async def open_project(self, data: dict[str, Any]) -> dict[str, Any]:
        """打开工作区中的项目。"""
        await self._open_entry(str(data.get("project_id", "")))
        return await self.snapshot()

    async def close_project(self, data: dict[str, Any]) -> dict[str, Any]:
        """关闭活动项目并回到项目首页。"""
        await self.close()
        return self.home()

    async def _open_entry(self, project_id: str) -> None:
        """启动工作区项目，成功后再替换当前活动运行时。"""
        target = self._workspace.resolve(project_id)
        runtime = open_runtime(target)
        try:
            await runtime.start()
        except Exception:
            await runtime.close()
            raise
        previous = self._runtime
        self._runtime = runtime
        self._active_id = project_id
        if previous is not None:
            await previous.close()

    def _require_runtime(self) -> StudioRuntime:
        """要求存在活动项目。"""
        if self._runtime is None:
            raise ValueError("当前没有打开项目")
        return self._runtime

    async def submit(self, data: dict[str, Any]) -> dict[str, Any]:
        """提交一次高层剧情输入。"""
        text = data.get("text", "")
        if not isinstance(text, str):
            raise ValueError("text 必须是字符串")
        note = data.get("note", "")
        if not isinstance(note, str):
            raise ValueError("note 必须是字符串")
        message_role = data.get("message_role", "user")
        if message_role not in {"user", "system"}:
            raise ValueError("message_role 必须是 user 或 system")
        source_id = data.get("source_id", "player")
        if not isinstance(source_id, str):
            raise ValueError("source_id 必须是字符串")
        verb = str(data.get("verb", "receive"))
        if verb not in SCRIPT_VERBS:
            if verb == "environment":
                raise ValueError("environment 不是提交动词，请改用 /api/event/run")
            raise ValueError(f"未知脚本动词: {verb}")
        reveals = _string_list(data.get("reveals", []), "reveals")
        targets = _string_list(data.get("targets", []), "targets")
        audience_roles = _string_list(
            data.get("audience_roles", []), "audience_roles"
        )
        options: dict[str, Any] = {
            "speaker": str(data.get("speaker", "")),
            "targets": targets,
            "note": note.strip(),
            "message_role": message_role,
            "source_id": source_id.strip(),
            "interrupt": _bool(data.get("interrupt", False), "interrupt"),
            "whisper": _bool(data.get("whisper", False), "whisper"),
            "audience_roles": audience_roles,
            "reveals": reveals,
        }
        if verb in {"receive", "announce", "say"} and "activation" in data:
            options["activation"] = data["activation"]
        if verb != "tell":
            options["max_depth"] = data.get("max_depth")
            options["speech_activation"] = data.get(
                "speech_activation", "auto"
            )
        runtime = self._require_runtime()
        return await runtime.submit(
            str(data.get("audience", "all")),
            text.strip(),
            verb=verb,
            **options,
        )

    async def run_event(self, data: dict[str, Any]) -> dict[str, Any]:
        """独立触发一个环境事件。"""
        runtime = self._require_runtime()
        return await runtime.run_event(str(data.get("event_id", "")))

    async def run_scene(self, data: dict[str, Any]) -> list[dict[str, Any]]:
        """触发一个场景的全部节拍。"""
        runtime = self._require_runtime()
        return await runtime.run_scene(str(data.get("scene_id", "")))

    async def run_scene_beat(self, data: dict[str, Any]) -> dict[str, Any]:
        """触发场景中的一个节拍。"""
        runtime = self._require_runtime()
        return await runtime.run_scene_beat(
            str(data.get("scene_id", "")),
            data.get("round_index", 0),
            data.get("beat_index", 0),
        )

    async def run_story(self, data: dict[str, Any]) -> dict[str, Any]:
        """推进故事树的最小一步（一个节拍）。"""
        runtime = self._require_runtime()
        return await runtime.run_story_step()

    async def advance_story(self, data: dict[str, Any]) -> dict[str, Any]:
        """执行当前回合的剩余节拍并推进到下一回合。"""
        runtime = self._require_runtime()
        return await runtime.advance_round()

    async def seek_story(self, data: dict[str, Any]) -> dict[str, Any]:
        """把故事树游标移动到指定节点、回合与节拍。"""
        node_id = data.get("node_id")
        if not isinstance(node_id, str) or not node_id:
            raise ValueError("node_id 必须是非空字符串")
        runtime = self._require_runtime()
        return await runtime.seek_node(
            node_id,
            data.get("round_cursor", 0),
            data.get("beat_cursor", 0),
        )

    async def choose_branch(self, data: dict[str, Any]) -> dict[str, Any]:
        """在等待分支时选择一条故事树出边。"""
        edge_id = data.get("edge_id")
        if not isinstance(edge_id, str) or not edge_id:
            raise ValueError("edge_id 必须是非空字符串")
        runtime = self._require_runtime()
        return await runtime.choose_branch(edge_id)

    async def reset_story(self, data: dict[str, Any]) -> dict[str, Any]:
        """把故事树游标恢复到根节点。"""
        runtime = self._require_runtime()
        return await runtime.reset_story()

    async def set_profile(self, data: dict[str, Any]) -> dict[str, Any]:
        """切换策略模板。"""
        runtime = self._require_runtime()
        await runtime.set_profile(str(data.get("profile", "")))
        return await runtime.snapshot_locked()

    async def update_project(self, data: dict[str, Any]) -> dict[str, Any]:
        """更新项目元数据。"""
        updates = data.get("updates")
        if not isinstance(updates, dict):
            raise ValueError("updates 必须是对象")
        runtime = self._require_runtime()
        await runtime.update_project(updates)
        return await runtime.snapshot_locked()

    async def role_history(self, data: dict[str, Any]) -> dict[str, Any]:
        """返回角色历史快照。"""
        runtime = self._require_runtime()
        role_id = self._known_role_id(runtime, data)
        limit = data.get("limit", 100)
        return {
            "role_id": role_id,
            "history": await runtime.role_history(role_id, limit),
        }

    async def role_records(self, data: dict[str, Any]) -> dict[str, Any]:
        """返回角色权威记录流。"""
        runtime = self._require_runtime()
        role_id = self._known_role_id(runtime, data)
        return {
            "role_id": role_id,
            "records": await runtime.role_records(role_id),
        }

    @staticmethod
    def _known_role_id(runtime: StudioRuntime, data: dict[str, Any]) -> str:
        """校验角色历史/记录请求的角色 id。"""
        role_id = str(data.get("role_id", "")).strip()
        if not role_id:
            raise ValueError("role_id 必须是非空字符串")
        if role_id not in runtime.project.role_map():
            raise ValueError(f"角色不存在: {role_id}")
        return role_id

    async def update_role(self, data: dict[str, Any]) -> dict[str, Any]:
        """更新角色内容。"""
        updates = data.get("updates")
        if not isinstance(updates, dict):
            raise ValueError("updates 必须是对象")
        runtime = self._require_runtime()
        await runtime.update_role(str(data.get("role_id", "")), updates)
        return await runtime.snapshot_locked()

    async def create_role(self, data: dict[str, Any]) -> dict[str, Any]:
        """新增角色。"""
        role = data.get("role")
        if not isinstance(role, dict):
            raise ValueError("role 必须是对象")
        runtime = self._require_runtime()
        await runtime.create_role(role)
        return await runtime.snapshot_locked()

    async def delete_role(self, data: dict[str, Any]) -> dict[str, Any]:
        """删除角色。"""
        runtime = self._require_runtime()
        await runtime.delete_role(str(data.get("role_id", "")))
        return await runtime.snapshot_locked()

    async def save_event(self, data: dict[str, Any]) -> dict[str, Any]:
        """新增或覆盖环境事件。"""
        event = data.get("event")
        if not isinstance(event, dict):
            raise ValueError("event 必须是对象")
        runtime = self._require_runtime()
        await runtime.save_event(event)
        return await runtime.snapshot_locked()

    async def delete_event(self, data: dict[str, Any]) -> dict[str, Any]:
        """删除环境事件。"""
        runtime = self._require_runtime()
        await runtime.delete_event(str(data.get("event_id", "")))
        return await runtime.snapshot_locked()

    async def save_scene(self, data: dict[str, Any]) -> dict[str, Any]:
        """新增或覆盖场景。"""
        scene = data.get("scene")
        if not isinstance(scene, dict):
            raise ValueError("scene 必须是对象")
        runtime = self._require_runtime()
        await runtime.save_scene(scene)
        return await runtime.snapshot_locked()

    async def delete_scene(self, data: dict[str, Any]) -> dict[str, Any]:
        """删除场景。"""
        runtime = self._require_runtime()
        await runtime.delete_scene(str(data.get("scene_id", "")))
        return await runtime.snapshot_locked()

    async def save_story(self, data: dict[str, Any]) -> dict[str, Any]:
        """整体替换故事树。"""
        tree = data.get("tree")
        if not isinstance(tree, dict):
            raise ValueError("tree 必须是对象")
        runtime = self._require_runtime()
        await runtime.save_story_tree(tree)
        return await runtime.snapshot_locked()

    async def save_fact(self, data: dict[str, Any]) -> dict[str, Any]:
        """新增或覆盖事实。"""
        fact = data.get("fact")
        if not isinstance(fact, dict):
            raise ValueError("fact 必须是对象")
        runtime = self._require_runtime()
        await runtime.save_fact(fact)
        return await runtime.snapshot_locked()

    async def delete_fact(self, data: dict[str, Any]) -> dict[str, Any]:
        """删除事实。"""
        runtime = self._require_runtime()
        await runtime.delete_fact(str(data.get("fact_id", "")))
        return await runtime.snapshot_locked()

    async def save_channel(self, data: dict[str, Any]) -> dict[str, Any]:
        """新增或覆盖通道。"""
        channel = data.get("channel")
        if not isinstance(channel, dict):
            raise ValueError("channel 必须是对象")
        runtime = self._require_runtime()
        await runtime.save_channel(channel)
        return await runtime.snapshot_locked()

    async def delete_channel(self, data: dict[str, Any]) -> dict[str, Any]:
        """删除通道。"""
        runtime = self._require_runtime()
        await runtime.delete_channel(
            str(data.get("source", "")), str(data.get("target", ""))
        )
        return await runtime.snapshot_locked()

    async def apply_channels(self, data: dict[str, Any]) -> dict[str, Any]:
        """用矩阵结果整体更新通道。"""
        channels = data.get("channels")
        if not isinstance(channels, list):
            raise ValueError("channels 必须是数组")
        runtime = self._require_runtime()
        await runtime.apply_channel_matrix(channels)
        return await runtime.snapshot_locked()

    async def save_stage(self, data: dict[str, Any]) -> dict[str, Any]:
        """保存舞台背景或角色站位。"""
        stage = data.get("stage")
        if not isinstance(stage, dict):
            raise ValueError("stage 必须是对象")
        runtime = self._require_runtime()
        await runtime.save_stage(stage)
        return await runtime.snapshot_locked()

    async def save(self) -> dict[str, Any]:
        """保存项目文件。"""
        await self._require_runtime().save()
        return {"ok": True}

    async def reset(self) -> dict[str, Any]:
        """重置当前运行。"""
        runtime = self._require_runtime()
        await runtime.reset()
        return await runtime.snapshot_locked()

    async def export(self) -> dict[str, Any]:
        """导出空闲点状态。"""
        return await self._require_runtime().export_state()

    async def import_state(self, data: dict[str, Any]) -> dict[str, Any]:
        """导入整份状态并返回最新快照。"""
        runtime = self._require_runtime()
        await runtime.import_state(data)
        return await runtime.snapshot_locked()


class StudioHTTPServer(ThreadingHTTPServer):
    """携带服务与事件循环的本地 HTTP 服务器。"""

    daemon_threads = True
    allow_reuse_address = False

    def __init__(
        self,
        address: tuple[str, int],
        service: StudioService,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        """绑定本地服务与异步循环。"""
        self.service = service
        self.loop = loop
        super().__init__(address, StudioRequestHandler)


class StudioRequestHandler(BaseHTTPRequestHandler):
    """提供固定静态页面与 JSON API 的请求处理器。"""

    server: StudioHTTPServer

    def do_GET(self) -> None:
        """返回 API 状态或静态资源。"""
        path = urlsplit(self.path).path
        if not self._host_allowed():
            self._send_json(403, {"error": "forbidden host"})
            return
        try:
            if path == "/api/state":
                self._send_json(200, self._call(self.server.service.snapshot()))
            elif path == "/api/live":
                self._send_json(200, self._call(self.server.service.live()))
            elif path == "/api/events":
                self._stream_events()
            elif path == "/api/project":
                snapshot = self._call(self.server.service.snapshot())
                if not snapshot.get("active"):
                    raise ValueError("当前没有打开项目")
                self._send_json(200, snapshot["project"])
            elif path == "/api/export":
                self._send_json(200, self._call(self.server.service.export()))
            else:
                self._send_static(path)
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
        except Exception as exc:
            self.log_error("GET %s failed: %s", path, exc)
            self._send_json(500, {"error": "internal server error"})

    def do_POST(self) -> None:
        """执行工作台命令并返回最新状态。"""
        path = urlsplit(self.path).path
        if not self._host_allowed():
            self._send_json(403, {"error": "forbidden host"})
            return
        service = self.server.service
        routes = {
            "/api/projects/preview-id": service.preview_project_id,
            "/api/projects/create": service.create_project,
            "/api/projects/open": service.open_project,
            "/api/projects/copy-example": service.copy_example,
            "/api/projects/duplicate": service.duplicate_project,
            "/api/projects/delete": service.delete_project,
            "/api/projects/close": service.close_project,
            "/api/project/update": service.update_project,
            "/api/submit": service.submit,
            "/api/event/run": service.run_event,
            "/api/event/save": service.save_event,
            "/api/event/delete": service.delete_event,
            "/api/scene/run": service.run_scene,
            "/api/scene/run-beat": service.run_scene_beat,
            "/api/scene/save": service.save_scene,
            "/api/scene/delete": service.delete_scene,
            "/api/story/run": service.run_story,
            "/api/story/advance": service.advance_story,
            "/api/story/seek": service.seek_story,
            "/api/story/branch": service.choose_branch,
            "/api/story/reset": service.reset_story,
            "/api/story/save": service.save_story,
            "/api/profile": service.set_profile,
            "/api/role": service.update_role,
            "/api/role/create": service.create_role,
            "/api/role/delete": service.delete_role,
            "/api/role/history": service.role_history,
            "/api/role/records": service.role_records,
            "/api/fact/save": service.save_fact,
            "/api/fact/delete": service.delete_fact,
            "/api/channel/save": service.save_channel,
            "/api/channel/delete": service.delete_channel,
            "/api/channels/apply": service.apply_channels,
            "/api/stage/save": service.save_stage,
            "/api/import": service.import_state,
            "/api/project/save": lambda _data: service.save(),
            "/api/reset": lambda _data: service.reset(),
        }
        handler = routes.get(path)
        if handler is None:
            self._send_json(404, {"error": "not found"})
            return
        try:
            data = self._read_json()
            self._send_json(200, self._call(handler(data)))
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
        except Exception as exc:
            self.log_error("POST %s failed: %s", path, exc)
            self._send_json(500, {"error": "internal server error"})

    def _stream_events(self) -> None:
        """推送 live 事件流与轻量修订号；客户端收到后按需刷新状态。"""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        last: str | None = None
        last_live_seq = 0
        last_ping = time.monotonic()
        try:
            while True:
                watch = self._call(self.server.service.watch())
                live = watch.get("live") or {}
                live_seq = live.get("seq") if isinstance(live, dict) else None
                now = time.monotonic()
                if isinstance(live_seq, int) and live_seq != last_live_seq:
                    payload = json.dumps(
                        {"live": live}, ensure_ascii=False
                    ).encode("utf-8")
                    self.wfile.write(b"data: " + payload + b"\n\n")
                    self.wfile.flush()
                    last_live_seq = live_seq
                    last_ping = now
                revision = watch.get("revision") or ""
                if revision and revision != last:
                    payload = json.dumps(
                        {"revision": revision}, ensure_ascii=False
                    ).encode("utf-8")
                    self.wfile.write(b"data: " + payload + b"\n\n")
                    self.wfile.flush()
                    last = revision
                    last_ping = now
                elif now - last_ping >= 15:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    last_ping = now
                time.sleep(0.4)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return
        except Exception:
            return

    def _host_allowed(self) -> bool:
        """本机绑定时只接受本机 Host，降低 DNS rebinding 攻击面。"""
        bound = str(self.server.server_address[0])
        if bound not in {"127.0.0.1", "::1", "localhost"}:
            return True
        host = urlsplit("//" + self.headers.get("Host", "")).hostname
        return host in {"127.0.0.1", "::1", "localhost"}

    def _read_json(self) -> dict[str, Any]:
        """读取有大小限制且必须声明 JSON 类型的请求体。"""
        content_type = (
            self.headers.get("Content-Type", "")
            .split(";", 1)[0]
            .strip()
            .lower()
        )
        if content_type != "application/json" and not content_type.endswith(
            "+json"
        ):
            raise ValueError("Content-Type 必须是 application/json")
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise ValueError("invalid Content-Length") from exc
        if length < 0 or length > _MAX_BODY_BYTES:
            raise ValueError("request body too large")
        payload = self.rfile.read(length)
        try:
            data = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("invalid JSON body") from exc
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def _call(self, coroutine: Any) -> Any:
        """把协程提交到服务事件循环并等待结果。

        超时只取消本次等待，已有写操作继续完成，不会把会话停在半途。
        """
        if self.server.loop.is_closed():
            coroutine.close()
            raise RuntimeError("studio loop closed")
        protected = _protected(coroutine)
        try:
            future = asyncio.run_coroutine_threadsafe(protected, self.server.loop)
        except Exception:
            protected.close()
            raise
        try:
            return future.result(timeout=90)
        except TimeoutError as exc:
            future.cancel()
            raise RuntimeError("studio operation timed out") from exc

    def _send_json(self, status: int, data: Any) -> None:
        """发送 JSON 响应。"""
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def _send_static(self, path: str) -> None:
        """发送白名单静态文件。"""
        if path in {"/", "/index.html"}:
            self._send_file(_WEB_ROOT / "index.html", "text/html; charset=utf-8")
            return
        if path == "/styles.css":
            self._send_file(_WEB_ROOT / "styles.css", "text/css; charset=utf-8")
            return
        if path.startswith("/js/") and path.endswith(".js"):
            relative = Path("js") / path[len("/js/") :]
            target = (self._web_root() / relative).resolve()
            try:
                target.relative_to(self._web_root() / "js")
            except ValueError:
                self._send_json(404, {"error": "not found"})
                return
            self._send_file(target, "text/javascript; charset=utf-8")
            return
        self._send_json(404, {"error": "not found"})

    def _web_root(self) -> Path:
        """返回前端根目录的解析路径。"""
        return _WEB_ROOT.resolve()

    def _send_file(self, path: Path, content_type: str) -> None:
        """发送静态文件内容；缺失文件按 404 返回。"""
        try:
            payload = path.read_bytes()
        except FileNotFoundError:
            self._send_json(404, {"error": "not found"})
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: Any) -> None:
        """保留基础错误日志但关闭每条请求的输出。"""
        if format.startswith("code"):
            super().log_message(format, *args)


async def serve(
    path: str | Path | None = None,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    workspace: str | Path | None = None,
    save_dir: str | Path | None = None,
) -> None:
    """启动本地工作台；无项目路径时显示项目首页。"""
    service = StudioService(
        workspace_root=workspace,
        project_path=path,
        save_dir=save_dir,
    )
    server = None
    try:
        await service.start()
        loop = asyncio.get_running_loop()
        try:
            server = StudioHTTPServer((host, port), service, loop)
        except OSError as exc:
            raise RuntimeError(
                f"无法绑定 {host}:{port}，端口可能已被另一个 Studio 实例占用；"
                "请停止旧实例或使用 --port 指定其他端口。"
            ) from exc
        thread = asyncio.to_thread(server.serve_forever)
        actual_host, actual_port = server.server_address[:2]
        print(f"Studio 工作台: http://{actual_host}:{actual_port}")
        await thread
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
        await service.close()
