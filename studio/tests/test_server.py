"""Studio 本地 HTTP 服务测试。"""

from __future__ import annotations

import asyncio
import json
import threading
import unittest
from pathlib import Path
from urllib.request import Request, urlopen

from studio.server import StudioHTTPServer, StudioService

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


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
            result = await asyncio.to_thread(
                _post_json,
                base + "/api/submit",
                {"audience": "lin", "text": "hello"},
            )
            self.assertEqual(result["submission"]["status"], "completed")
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
