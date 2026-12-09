"""Studio 本地 HTTP 服务测试。"""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import threading
import unittest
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
            service = StudioService(path)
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

    async def test_service_import_round_trip(self) -> None:
        """服务层导出后可清空并导入，恢复提交与输出投影。"""
        service = StudioService(EXAMPLES / "story.json")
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
        service = StudioService(EXAMPLES / "story.json")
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
        finally:
            await service.close()


class ServerTests(unittest.IsolatedAsyncioTestCase):
    """验证网页 API 的状态读取与输入提交。"""

    async def test_http_state_and_submit(self) -> None:
        """服务应返回项目快照并接受一次玩家输入。"""
        service = StudioService(EXAMPLES / "story.json")
        await service.start()
        server = StudioHTTPServer(
            ("127.0.0.1", 0), service, asyncio.get_running_loop()
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            host, port = server.server_address[:2]
            base = f"http://{host}:{port}"
            snapshot = await asyncio.to_thread(_get_json, base + "/api/state")
            self.assertEqual(snapshot["project"]["name"], "雾港来信")
            self.assertFalse(snapshot["project_dirty"])
            self.assertEqual(snapshot["outputs_total"], 0)
            self.assertIn("events_total", snapshot)
            result = await asyncio.to_thread(
                _post_json,
                base + "/api/submit",
                {"audience": "lin", "text": "hello"},
            )
            self.assertEqual(result["submission"]["status"], "completed")
            snapshot = await asyncio.to_thread(_get_json, base + "/api/state")
            self.assertEqual(snapshot["outputs_total"], 1)
            self.assertGreater(snapshot["events_total"], 0)
            for path, marker in (
                ("/", "NPC Studio"),
                ("/app.js", "submit-form"),
                ("/styles.css", "--accent"),
            ):
                request = Request(base + path, method="GET")
                with urlopen(request, timeout=10) as response:
                    body = response.read().decode("utf-8")
                    self.assertIn(marker, body)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
            await service.close()

    async def test_http_rejects_non_json_and_foreign_host(self) -> None:
        """跨站表单与 DNS rebinding 不能借本机工作台执行写操作。"""
        service = StudioService(EXAMPLES / "story.json")
        await service.start()
        server = StudioHTTPServer(
            ("127.0.0.1", 0), service, asyncio.get_running_loop()
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            host, port = server.server_address[:2]
            base = f"http://{host}:{port}"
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
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
            await service.close()

    async def test_http_project_commands_export_and_guards(self) -> None:
        """项目读取、角色/模板/重置命令、导出、路径与体积防护可用。"""
        with tempfile.TemporaryDirectory() as directory:
            project_path = Path(directory) / "story.json"
            shutil.copy(EXAMPLES / "story.json", project_path)
            service = StudioService(project_path)
            await service.start()
            server = StudioHTTPServer(
                ("127.0.0.1", 0), service, asyncio.get_running_loop()
            )
            thread = threading.Thread(
                target=server.serve_forever, daemon=True
            )
            thread.start()
            try:
                host, port = server.server_address[:2]
                base = f"http://{host}:{port}"

                project = await asyncio.to_thread(
                    _get_json, base + "/api/project"
                )
                self.assertEqual(project["name"], "雾港来信")
                exported = await asyncio.to_thread(
                    _get_json, base + "/api/export"
                )
                self.assertIn("records", exported)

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
                scene = await asyncio.to_thread(
                    _post_json,
                    base + "/api/scene/run",
                    {"scene_id": "chapter1"},
                )
                self.assertIsInstance(scene, dict)
                script = await asyncio.to_thread(
                    _post_json, base + "/api/script/run", {}
                )
                self.assertEqual(len(script), 2)
                single = await asyncio.to_thread(
                    _post_json, base + "/api/script/run", {"index": 0}
                )
                self.assertEqual(len(single), 1)
                self.assertEqual(single[0]["submission"]["status"], "completed")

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
                script_state = await asyncio.to_thread(
                    _post_json,
                    base + "/api/script/save",
                    {"step": {"verb": "tell", "target": "lin", "text": "临时"}},
                )
                self.assertEqual(len(script_state["project"]["script"]), 3)
                moved = await asyncio.to_thread(
                    _post_json,
                    base + "/api/script/move",
                    {"index": 2, "offset": -1},
                )
                self.assertEqual(
                    moved["project"]["script"][1]["text"], "临时"
                )
                await asyncio.to_thread(
                    _post_json, base + "/api/script/delete", {"index": 1}
                )
                scene_state = await asyncio.to_thread(
                    _post_json,
                    base + "/api/scene/delete",
                    {"scene_id": "chapter1"},
                )
                self.assertEqual(
                    [item["id"] for item in scene_state["project"]["scenes"]],
                    ["chapter2"],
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
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)
                await service.close()


def _get_json(url: str) -> dict:
    """在线程中读取 JSON 响应。"""
    with urlopen(url, timeout=10) as response:
        return json.load(response)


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
