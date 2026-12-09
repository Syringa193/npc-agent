"""Studio 本地 HTTP 服务与网页工作台 API。

ThreadingHTTPServer 只处理线程侧 IO，所有协程通过 run_coroutine_threadsafe 回到
同一个事件循环串行执行；请求体有大小限制，静态资源使用白名单路径。
"""

from __future__ import annotations

import asyncio
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from studio.engine import open_runtime
from studio.project import SCRIPT_VERBS

_MAX_BODY_BYTES = 1_048_576
_WEB_ROOT = Path(__file__).resolve().parent / "web"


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
    """把 Studio 运行时能力收敛为网页 API 服务。"""

    def __init__(self, path: str | Path, *, save_dir: str | Path | None = None) -> None:
        """加载项目但不立即启动会话。"""
        self._runtime = open_runtime(path, save_dir=save_dir)

    async def start(self) -> None:
        """启动底层会话。"""
        await self._runtime.start()

    async def close(self) -> None:
        """停止底层会话并关闭其记录存储。"""
        await self._runtime.close()

    async def snapshot(self) -> dict[str, Any]:
        """返回工作台状态。"""
        return await self._runtime.snapshot_locked()

    async def revision(self) -> str:
        """返回 SSE 使用的轻量修订号。"""
        return await self._runtime.revision_locked()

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
        return await self._runtime.submit(
            str(data.get("audience", "all")),
            text.strip(),
            verb=verb,
            **options,
        )

    async def run_scene(self, data: dict[str, Any]) -> dict[str, Any]:
        """触发指定场景。"""
        return await self._runtime.run_scene(str(data.get("scene_id", "")))

    async def run_script(self, data: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """回放项目脚本；给定 index 时只执行该步。"""
        index = (data or {}).get("index")
        return await self._runtime.run_script(index)

    async def set_profile(self, data: dict[str, Any]) -> dict[str, Any]:
        """切换策略模板。"""
        await self._runtime.set_profile(str(data.get("profile", "")))
        return await self._runtime.snapshot_locked()

    async def update_role(self, data: dict[str, Any]) -> dict[str, Any]:
        """更新角色内容。"""
        updates = data.get("updates")
        if not isinstance(updates, dict):
            raise ValueError("updates 必须是对象")
        await self._runtime.update_role(str(data.get("role_id", "")), updates)
        return await self._runtime.snapshot_locked()

    async def create_role(self, data: dict[str, Any]) -> dict[str, Any]:
        """新增角色。"""
        role = data.get("role")
        if not isinstance(role, dict):
            raise ValueError("role 必须是对象")
        await self._runtime.create_role(role)
        return await self._runtime.snapshot_locked()

    async def delete_role(self, data: dict[str, Any]) -> dict[str, Any]:
        """删除角色。"""
        await self._runtime.delete_role(str(data.get("role_id", "")))
        return await self._runtime.snapshot_locked()

    async def save_scene(self, data: dict[str, Any]) -> dict[str, Any]:
        """新增或覆盖场景。"""
        scene = data.get("scene")
        if not isinstance(scene, dict):
            raise ValueError("scene 必须是对象")
        await self._runtime.save_scene(scene)
        return await self._runtime.snapshot_locked()

    async def delete_scene(self, data: dict[str, Any]) -> dict[str, Any]:
        """删除场景。"""
        await self._runtime.delete_scene(str(data.get("scene_id", "")))
        return await self._runtime.snapshot_locked()

    async def save_script_step(self, data: dict[str, Any]) -> dict[str, Any]:
        """追加或替换一条剧情步骤。"""
        step = data.get("step")
        if not isinstance(step, dict):
            raise ValueError("step 必须是对象")
        index = data.get("index")
        await self._runtime.save_script_step(step, index)
        return await self._runtime.snapshot_locked()

    async def delete_script_step(self, data: dict[str, Any]) -> dict[str, Any]:
        """删除一条剧情步骤。"""
        await self._runtime.delete_script_step(data.get("index"))
        return await self._runtime.snapshot_locked()

    async def move_script_step(self, data: dict[str, Any]) -> dict[str, Any]:
        """移动一条剧情步骤。"""
        await self._runtime.move_script_step(
            data.get("index"), data.get("offset")
        )
        return await self._runtime.snapshot_locked()

    async def save_fact(self, data: dict[str, Any]) -> dict[str, Any]:
        """新增或替换事实。"""
        fact = data.get("fact")
        if not isinstance(fact, dict):
            raise ValueError("fact 必须是对象")
        await self._runtime.save_fact(fact)
        return await self._runtime.snapshot_locked()

    async def delete_fact(self, data: dict[str, Any]) -> dict[str, Any]:
        """删除事实。"""
        await self._runtime.delete_fact(str(data.get("fact_id", "")))
        return await self._runtime.snapshot_locked()

    async def save_channel(self, data: dict[str, Any]) -> dict[str, Any]:
        """新增或替换通道。"""
        channel = data.get("channel")
        if not isinstance(channel, dict):
            raise ValueError("channel 必须是对象")
        await self._runtime.save_channel(channel)
        return await self._runtime.snapshot_locked()

    async def delete_channel(self, data: dict[str, Any]) -> dict[str, Any]:
        """删除通道。"""
        await self._runtime.delete_channel(
            str(data.get("source", "")), str(data.get("target", ""))
        )
        return await self._runtime.snapshot_locked()

    async def save(self) -> dict[str, Any]:
        """保存项目文件。"""
        await self._runtime.save()
        return {"ok": True}

    async def reset(self) -> dict[str, Any]:
        """重置当前运行。"""
        await self._runtime.reset()
        return await self._runtime.snapshot_locked()

    async def export(self) -> dict[str, Any]:
        """导出空闲点状态。"""
        return await self._runtime.export_state()

    async def import_state(self, data: dict[str, Any]) -> dict[str, Any]:
        """导入整份状态并返回最新快照。"""
        await self._runtime.import_state(data)
        return await self._runtime.snapshot_locked()


class StudioHTTPServer(ThreadingHTTPServer):
    """携带服务与事件循环的本地 HTTP 服务器。"""

    daemon_threads = True
    allow_reuse_address = True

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
            elif path == "/api/events":
                self._stream_events()
            elif path == "/api/project":
                snapshot = self._call(self.server.service.snapshot())
                self._send_json(200, snapshot["project"])
            elif path == "/api/export":
                self._send_json(200, self._call(self.server.service.export()))
            elif path in {"/", "/index.html"}:
                self._send_file("index.html", "text/html; charset=utf-8")
            elif path == "/app.js":
                self._send_file("app.js", "text/javascript; charset=utf-8")
            elif path == "/styles.css":
                self._send_file("styles.css", "text/css; charset=utf-8")
            else:
                self._send_json(404, {"error": "not found"})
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
            "/api/submit": service.submit,
            "/api/scene/run": service.run_scene,
            "/api/script/run": service.run_script,
            "/api/profile": service.set_profile,
            "/api/role": service.update_role,
            "/api/role/create": service.create_role,
            "/api/role/delete": service.delete_role,
            "/api/scene/save": service.save_scene,
            "/api/scene/delete": service.delete_scene,
            "/api/script/save": service.save_script_step,
            "/api/script/delete": service.delete_script_step,
            "/api/script/move": service.move_script_step,
            "/api/fact/save": service.save_fact,
            "/api/fact/delete": service.delete_fact,
            "/api/channel/save": service.save_channel,
            "/api/channel/delete": service.delete_channel,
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
        """推送轻量修订号；客户端收到后用既有接口刷新状态。"""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        last: str | None = None
        last_ping = time.monotonic()
        try:
            while True:
                revision = self._call(self.server.service.revision())
                now = time.monotonic()
                if revision != last:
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
                time.sleep(0.5)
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
        future = asyncio.run_coroutine_threadsafe(
            _protected(coroutine), self.server.loop
        )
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

    def _send_file(self, name: str, content_type: str) -> None:
        """发送白名单静态文件。"""
        payload = (_WEB_ROOT / name).read_bytes()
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
    path: str | Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    save_dir: str | Path | None = None,
) -> None:
    """启动本地工作台并等待进程结束。"""
    service = StudioService(path, save_dir=save_dir)
    server = None
    try:
        await service.start()
        loop = asyncio.get_running_loop()
        server = StudioHTTPServer((host, port), service, loop)
        thread = asyncio.to_thread(server.serve_forever)
        actual_host, actual_port = server.server_address[:2]
        print(f"Studio 工作台: http://{actual_host}:{actual_port}")
        await thread
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
        await service.close()
