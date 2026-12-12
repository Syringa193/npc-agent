"""Studio 本地 HTTP 服务测试。"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import tempfile
import threading
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from studio.project import load_project
from studio.server import StudioHTTPServer, StudioService

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


class ServiceValidationTests(unittest.IsolatedAsyncioTestCase):
    """服务边界校验：呈现方式与来源字段在进入运行时前拒绝。"""

    async def test_service_save_awaits_runtime_save(self) -> None:
        """服务层保存必须等待运行时原子写入完成。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "project.json"
            shutil.copy(EXAMPLES / "story.json", path)
            service = StudioService(project_path=path)
            await service.start()
            try:
                await service.update_role(
                    {
                        "role_id": "lin",
                        "updates": {"persona": "服务层保存测试"},
                    }
                )
                await service.save()
                saved = load_project(path)
            finally:
                await service.close()
        role = next(item for item in saved.roles if item.id == "lin")
        self.assertEqual(role.persona, "服务层保存测试")

    async def test_service_preview_project_id(self) -> None:
        """服务目录预览不创建项目，并显示最终目录名。"""
        with tempfile.TemporaryDirectory() as directory:
            service = StudioService(workspace_root=directory)
            await service.start()
            try:
                preview = await service.preview_project_id(
                    {"name": "测试空ID", "project_id": ""}
                )
                self.assertRegex(
                    preview["project_id"], re.compile(r"^project-\d{8}$")
                )
                self.assertTrue(preview["available"])
                self.assertEqual(service.home()["projects"], [])
            finally:
                await service.close()

    async def test_service_workspace_project_lifecycle(self) -> None:
        """工作区项目可以创建、复制定义并删除，删除活动项目会先关闭。"""
        with tempfile.TemporaryDirectory() as directory:
            service = StudioService(workspace_root=directory)
            await service.start()
            try:
                created = await service.create_project(
                    {
                        "name": "Alpha",
                        "project_id": "alpha",
                        "template": "blank",
                    }
                )
                self.assertTrue(created["active"])
                duplicated = await service.duplicate_project(
                    {
                        "project_id": "alpha",
                        "name": "Alpha Copy",
                        "new_project_id": "alpha-copy",
                    }
                )
                self.assertIn(
                    "alpha-copy",
                    [item["id"] for item in duplicated["projects"]],
                )
                self.assertEqual(
                    duplicated["created_project"]["role_count"], 0
                )
                await service.delete_project({"project_id": "alpha-copy"})
                self.assertNotIn(
                    "alpha-copy",
                    [item["id"] for item in service.home()["projects"]],
                )
                after = await service.delete_project({"project_id": "alpha"})
                self.assertFalse(after["active"])
            finally:
                await service.close()

    async def test_provider_update_restarts_and_records_requests(self) -> None:
        """模型配置可在线切换，请求记录包含最终消息供调试视图读取。"""
        service = StudioService(project_path=EXAMPLES / "story.json")
        await service.start()
        try:
            snapshot = await service.snapshot()
            self.assertEqual(
                snapshot["project"]["provider"]["kind"], "scripted"
            )
            updated = await service.update_project(
                {
                    "updates": {
                        "provider": {
                            "kind": "mock",
                            "model": "mock",
                            "temperature": 0.5,
                            "responses": [],
                            "pricing": {},
                        }
                    }
                }
            )
            self.assertEqual(updated["project"]["provider"]["kind"], "mock")
            self.assertEqual(
                set(updated["provider_env"]),
                {"base_url", "api_key", "model"},
            )
            await service.submit({"audience": "lin", "text": "hello"})
            snapshot = await service.snapshot()
            requests = [
                item
                for item in snapshot["trace"]
                if item["name"] == "model_request"
            ]
            self.assertTrue(requests)
            self.assertTrue(requests[-1]["data"]["messages"])
        finally:
            await service.close()

    async def test_service_import_round_trip(self) -> None:
        """服务层导出后可清空并导入，恢复提交与输出投影。"""
        service = StudioService(project_path=EXAMPLES / "story.json")
        await service.start()
        try:
            await service.submit({"audience": "lin", "text": "hello"})
            payload = await service.export()
            await service.reset()
            await service.import_state(payload)
            snapshot = await service.snapshot()
        finally:
            await service.close()
        self.assertEqual(snapshot["outputs_total"], 1)
        self.assertEqual(snapshot["submissions_total"], 1)

    async def test_submit_rejects_invalid_presentation_fields(self) -> None:
        """message_role 只允许 user/system，source_id 必须非空。"""
        service = StudioService(project_path=EXAMPLES / "story.json")
        await service.start()
        try:
            with self.assertRaisesRegex(ValueError, "message_role"):
                await service.submit(
                    {"audience": "lin", "text": "hello", "message_role": "tool"}
                )
            with self.assertRaisesRegex(ValueError, "source_id"):
                await service.submit(
                    {"audience": "lin", "text": "hello", "source_id": "  "}
                )
            with self.assertRaisesRegex(ValueError, "未知脚本动词"):
                await service.submit(
                    {"verb": "dance", "audience": "lin", "text": "hello"}
                )
            with self.assertRaisesRegex(ValueError, "/api/event/run"):
                await service.submit(
                    {"verb": "environment", "audience": "lin", "text": "hello"}
                )
        finally:
            await service.close()


class ServerTests(unittest.IsolatedAsyncioTestCase):
    """验证网页 API 的状态读取与输入提交。"""

    async def test_http_state_and_submit(self) -> None:
        """服务应返回项目快照并接受一次玩家输入。"""
        async with _serve(EXAMPLES / "story.json") as base:
            snapshot = await asyncio.to_thread(_get_json, base + "/api/state")
            self.assertEqual(snapshot["project"]["name"], "雾港来信")
            self.assertFalse(snapshot["project_dirty"])
            self.assertFalse(snapshot["autosave"])
            self.assertTrue(snapshot["workspace"]["studio"]["version"])
            self.assertEqual(snapshot["outputs_total"], 0)
            self.assertIn("trace_total", snapshot)
            result = await asyncio.to_thread(
                _post_json,
                base + "/api/submit",
                {"audience": "lin", "text": "hello"},
            )
            self.assertEqual(result["submission"]["status"], "completed")
            snapshot = await asyncio.to_thread(_get_json, base + "/api/state")
            self.assertEqual(snapshot["outputs_total"], 1)
            self.assertGreater(snapshot["trace_total"], 0)
            for path, marker in (
                ("/", "NPC Studio"),
                ("/js/app.js", "Studio 工作台入口"),
                ("/styles.css", "--accent"),
            ):
                request = Request(base + path, method="GET")
                with urlopen(request, timeout=10) as response:
                    body = response.read().decode("utf-8")
                    self.assertIn(marker, body)
            with self.assertRaises(HTTPError) as missing:
                urlopen(base + "/js/nonexistent.js", timeout=10)
            self.assertEqual(missing.exception.code, 404)

    async def test_http_events_streams_revision(self) -> None:
        """SSE 端点先推送一条带修订号的 data 事件。"""
        async with _serve(EXAMPLES / "story.json") as base:
            line = await asyncio.to_thread(
                _first_sse_line, base + "/api/events"
            )
            self.assertTrue(line.startswith("data: "))
            payload = json.loads(line[len("data: ") :])
            self.assertEqual(len(payload["revision"]), 12)

    async def test_http_rejects_non_json_and_foreign_host(self) -> None:
        """跨站表单与 DNS rebinding 不能借本机工作台执行写操作。"""
        async with _serve(EXAMPLES / "story.json") as base:
            plain = Request(
                base + "/api/submit",
                data=json.dumps(
                    {"audience": "lin", "text": "hello"}
                ).encode("utf-8"),
                headers={"Content-Type": "text/plain"},
                method="POST",
            )
            with self.assertRaises((HTTPError, ConnectionError)) as non_json:
                urlopen(plain, timeout=10)
            if isinstance(non_json.exception, HTTPError):
                self.assertEqual(non_json.exception.code, 400)

            foreign = Request(
                base + "/api/state",
                headers={"Host": "evil.example"},
                method="GET",
            )
            with self.assertRaises(HTTPError) as wrong_host:
                urlopen(foreign, timeout=10)
            self.assertEqual(wrong_host.exception.code, 403)

    async def test_http_project_commands_export_and_guards(self) -> None:
        """项目读取、角色/模板/重置命令、导出、路径与体积防护可用。"""
        with tempfile.TemporaryDirectory() as directory:
            project_path = Path(directory) / "story.json"
            shutil.copy(EXAMPLES / "story.json", project_path)
            async with _serve(project_path) as base:
                project = await asyncio.to_thread(
                    _get_json, base + "/api/project"
                )
                self.assertEqual(project["name"], "雾港来信")
                exported = await asyncio.to_thread(
                    _get_json, base + "/api/export"
                )
                self.assertIn("records", exported)
                project_update = await asyncio.to_thread(
                    _post_json,
                    base + "/api/project/update",
                    {"updates": {"description": "HTTP 项目描述"}},
                )
                self.assertEqual(
                    project_update["project"]["description"], "HTTP 项目描述"
                )

                staged = await asyncio.to_thread(
                    _post_json,
                    base + "/api/stage/save",
                    {
                        "stage": {
                            "background": "#203040",
                            "nodes": {
                                "lin": {"x": 25, "y": 50},
                                "zhou": {"x": 75, "y": 50},
                            },
                        }
                    },
                )
                self.assertEqual(
                    staged["project"]["stage"]["background"], "#203040"
                )
                self.assertEqual(
                    len(staged["project"]["stage"]["nodes"]), 2
                )

                for payload in ({}, {"role_id": "ghost"}):
                    request = Request(
                        base + "/api/role/history",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with self.assertRaises(HTTPError) as invalid:
                        await asyncio.to_thread(
                            urlopen, request, timeout=10
                        )
                    self.assertEqual(invalid.exception.code, 400)

                updated = await asyncio.to_thread(
                    _post_json,
                    base + "/api/role",
                    {
                        "role_id": "lin",
                        "updates": {"persona": "HTTP 更新"},
                    },
                )
                role = next(
                    item
                    for item in updated["project"]["roles"]
                    if item["id"] == "lin"
                )
                self.assertEqual(role["persona"], "HTTP 更新")

                created = await asyncio.to_thread(
                    _post_json,
                    base + "/api/role/create",
                    {
                        "role": {
                            "id": "observer",
                            "name": "观察者",
                            "persona": "记录一切。",
                        }
                    },
                )
                self.assertIn(
                    "observer",
                    [item["id"] for item in created["project"]["roles"]],
                )
                removed = await asyncio.to_thread(
                    _post_json,
                    base + "/api/role/delete",
                    {"role_id": "observer"},
                )
                self.assertNotIn(
                    "observer",
                    [item["id"] for item in removed["project"]["roles"]],
                )

                profile = await asyncio.to_thread(
                    _post_json,
                    base + "/api/profile",
                    {"profile": "reactive"},
                )
                self.assertIn("project", profile)
                event_run = await asyncio.to_thread(
                    _post_json,
                    base + "/api/event/run",
                    {"event_id": "chapter1"},
                )
                self.assertEqual(
                    event_run["submission"]["audience"], "event → chapter1"
                )
                story_run = await asyncio.to_thread(
                    _post_json, base + "/api/story/run", {}
                )
                self.assertEqual(
                    story_run["submission"]["audience"], "event → chapter1"
                )
                live = await asyncio.to_thread(
                    _get_json, base + "/api/live"
                )
                self.assertGreater(live["seq"], 0)
                self.assertTrue(live["events"])
                self.assertFalse(live["active"])
                seek = await asyncio.to_thread(
                    _post_json,
                    base + "/api/story/seek",
                    {
                        "node_id": "story-2",
                        "round_cursor": 0,
                        "beat_cursor": 0,
                    },
                )
                self.assertEqual(seek["current_node"], "story-2")
                self.assertEqual(seek["path"], ["story-1", "story-2"])
                reset_story = await asyncio.to_thread(
                    _post_json, base + "/api/story/reset", {}
                )
                self.assertEqual(reset_story["current_node"], "story-1")
                advance = await asyncio.to_thread(
                    _post_json, base + "/api/story/advance", {}
                )
                self.assertIn("story_state", advance)
                self.assertTrue(advance.get("round") is not None)
                beat_run = await asyncio.to_thread(
                    _post_json,
                    base + "/api/scene/run-beat",
                    {
                        "scene_id": "main",
                        "round_index": 0,
                        "beat_index": 0,
                    },
                )
                self.assertIn("submission", beat_run)

                fact_state = await asyncio.to_thread(
                    _post_json,
                    base + "/api/fact/save",
                    {
                        "fact": {
                            "id": "temp_fact",
                            "text": "临时事实",
                            "known_by": ["lin"],
                        }
                    },
                )
                self.assertTrue(
                    any(
                        item["id"] == "temp_fact"
                        for item in fact_state["facts"]
                    )
                )
                await asyncio.to_thread(
                    _post_json,
                    base + "/api/fact/delete",
                    {"fact_id": "temp_fact"},
                )
                channel_state = await asyncio.to_thread(
                    _post_json,
                    base + "/api/channel/save",
                    {
                        "channel": {
                            "source": "lin",
                            "target": "zhou",
                            "can_activate": False,
                        }
                    },
                )
                self.assertTrue(channel_state["project"]["channels"])
                await asyncio.to_thread(
                    _post_json,
                    base + "/api/channel/delete",
                    {"source": "lin", "target": "zhou"},
                )
                matrix_state = await asyncio.to_thread(
                    _post_json,
                    base + "/api/channels/apply",
                    {
                        "channels": [
                            {"source": "lin", "target": "zhou"},
                            {"source": "zhou", "target": "lin"},
                        ]
                    },
                )
                self.assertEqual(
                    {
                        (item["source"], item["target"])
                        for item in matrix_state["project"]["channels"]
                    },
                    {("lin", "zhou"), ("zhou", "lin")},
                )
                event_state = await asyncio.to_thread(
                    _post_json,
                    base + "/api/event/save",
                    {
                        "event": {
                            "id": "temp_event",
                            "name": "临时事件",
                            "kind": "test",
                            "text": "临时环境事件。",
                        }
                    },
                )
                self.assertTrue(
                    any(
                        item["id"] == "temp_event"
                        for item in event_state["project"]["events"]
                    )
                )
                await asyncio.to_thread(
                    _post_json,
                    base + "/api/event/delete",
                    {"event_id": "temp_event"},
                )

                scene_state = await asyncio.to_thread(
                    _post_json,
                    base + "/api/scene/save",
                    {
                        "scene": {
                            "id": "temp_scene",
                            "name": "临时场景",
                            "participants": ["lin"],
                            "rounds": [
                                {
                                    "label": "",
                                    "beats": [
                                        {
                                            "verb": "ask",
                                            "target": "lin",
                                            "text": "临时提问",
                                        }
                                    ],
                                }
                            ],
                            "end_when": [],
                        }
                    },
                )
                self.assertTrue(
                    any(
                        item["id"] == "temp_scene"
                        for item in scene_state["project"]["scenes"]
                    )
                )
                await asyncio.to_thread(
                    _post_json,
                    base + "/api/scene/delete",
                    {"scene_id": "temp_scene"},
                )

                story_state = await asyncio.to_thread(
                    _post_json,
                    base + "/api/story/save",
                    {
                        "tree": {
                            "root_id": "only",
                            "nodes": [{"id": "only", "scene_id": "main"}],
                            "edges": [],
                        }
                    },
                )
                self.assertEqual(
                    len(story_state["project"]["story_tree"]["nodes"]), 1
                )

                reset = await asyncio.to_thread(
                    _post_json, base + "/api/reset", {}
                )
                self.assertEqual(reset["outputs_total"], 0)
                saved = await asyncio.to_thread(
                    _post_json, base + "/api/project/save", {}
                )
                self.assertTrue(saved["ok"])

                with self.assertRaises(HTTPError) as traversal:
                    urlopen(base + "/..%2fserver.py", timeout=10)
                self.assertEqual(traversal.exception.code, 404)

                oversized = Request(
                    base + "/api/submit",
                    data=b'{"x":"' + b"a" * 1_100_000 + b'"}',
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(
                    (HTTPError, ConnectionError)
                ) as too_large:
                    urlopen(oversized, timeout=20)
                if isinstance(too_large.exception, HTTPError):
                    self.assertEqual(too_large.exception.code, 400)


@asynccontextmanager
async def _serve(project: Path):
    """启动项目服务与后台 HTTP 线程，并返回本机 base URL。"""
    service = StudioService(project_path=project)
    await service.start()
    server = StudioHTTPServer(
        ("127.0.0.1", 0), service, asyncio.get_running_loop()
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address[:2]
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        await service.close()


def _get_json(url: str) -> dict:
    """在线程中读取 JSON 响应。"""
    with urlopen(url, timeout=10) as response:
        return json.load(response)


def _first_sse_line(url: str) -> str:
    """读取 SSE 流的第一条完整事件行。"""
    with urlopen(url, timeout=10) as response:
        return response.readline().decode("utf-8").strip()


def _post_json(url: str, data: dict) -> dict:
    """在线程中提交 JSON 并读取响应。"""
    request = Request(
        url,
        data=json.dumps(data).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(request, timeout=20) as response:
        return json.load(response)


if __name__ == "__main__":
    unittest.main()
