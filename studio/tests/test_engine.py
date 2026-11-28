"""Studio 独立运行时测试。"""

from __future__ import annotations

import unittest
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar

from conversation.role.types import HistoryEntry, LLMRequest, LLMResponse
from studio.project import StudioProject
from studio.engine import MemoryRoleStore, StudioRuntime, open_runtime
from studio.recorder import EventRecorder
from studio.providers import ConfiguredProvider
from studio.templates import make_template

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


class MemoryRoleStoreTests(unittest.TestCase):
    """Studio 内存存储与角色历史之间的复制隔离。"""

    def test_load_and_save_deep_copy_history(self):
        """保存和读取都不会共享 HistoryEntry 或嵌套 payload。"""
        store = MemoryRoleStore()
        entry = HistoryEntry("observation", {"nested": {"value": 1}}, seq=1)
        store.save("x", [entry])
        entry.payload["nested"]["value"] = 2
        loaded = store.load("x")
        self.assertEqual(loaded.history[0].payload["nested"]["value"], 1)
        loaded.history[0].payload["nested"]["value"] = 3
        self.assertEqual(store.load("x").history[0].payload["nested"]["value"], 1)


class EventRecorderTests(unittest.TestCase):
    """事件追踪快照与内部缓冲隔离。"""

    def test_since_and_snapshot_are_deep_copies(self):
        """调用方修改事件嵌套数据不能污染记录器。"""
        recorder = EventRecorder()

        @dataclass
        class Event:
            """带稳定名称的测试事件。"""

            name: ClassVar[str] = "test_event"
            data: dict = field(default_factory=lambda: {"nested": {"value": 1}})

        recorder.record(Event())
        snapshot = recorder.snapshot()
        snapshot[0]["data"]["data"]["nested"]["value"] = 2
        self.assertEqual(
            recorder.snapshot()[0]["data"]["data"]["nested"]["value"], 1
        )
        sliced = recorder.since(0)
        sliced[0]["name"] = "changed"
        self.assertEqual(recorder.snapshot()[0]["name"], "test_event")


class ConfiguredProviderTests(unittest.IsolatedAsyncioTestCase):
    """Studio 项目配置覆盖 provider 请求默认值。"""

    async def test_project_model_and_temperature_are_applied(self):
        """内层 provider 收到项目指定的模型与温度。"""
        class Inner:
            """记录请求的测试 provider。"""

            def __init__(self):
                """初始化请求列表。"""
                self.requests = []

            async def complete(self, request):
                """记录请求并返回空响应。"""
                self.requests.append(request)
                return LLMResponse(text="ok")

        inner = Inner()
        provider = ConfiguredProvider(inner, model="project-model", temperature=0.2)
        await provider.complete(
            LLMRequest(messages=[], model="other", temperature=0.9)
        )
        self.assertEqual(inner.requests[0].model, "project-model")
        self.assertEqual(inner.requests[0].temperature, 0.2)


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    """验证装配、提交、事实揭示、策略切换与状态导出。"""

    async def test_speech_submission_records_text_only(self) -> None:
        """纯说话项目只产生 Say 输出并记录完整事件链。"""
        runtime = open_runtime(EXAMPLES / "story.json")
        await runtime.start()
        try:
            result = await runtime.submit("lin", "hello")
            snapshot = runtime.snapshot()
            self.assertEqual(result["submission"]["status"], "completed")
            self.assertEqual(len(snapshot["outputs"]), 1)
            self.assertEqual(snapshot["outputs"][0]["action_type"], "Say")
            event_names = {event["name"] for event in result["events"]}
            self.assertIn("turn_completed", event_names)
            self.assertIn("action_executed", event_names)
            self.assertNotIn("output_dispatch_failed", event_names)
            self.assertNotIn("compensation_needed", event_names)
            self.assertEqual(len(runtime.provider.requests), 1)
        finally:
            await runtime.stop()

    async def test_scene_reveals_fact_before_context(self) -> None:
        """场景揭示应在生成上下文前更新知识持有者。"""
        runtime = open_runtime(EXAMPLES / "story.json")
        await runtime.start()
        try:
            await runtime.run_scene("chapter2")
            fact = next(item for item in runtime.snapshot()["facts"] if item["id"] == "cut_wire")
            self.assertIn("lin", fact["holders"])
            self.assertIn("zhou", fact["holders"])
            self.assertTrue(runtime.provider.requests)
            for request in runtime.provider.requests:
                content = "\n".join(message.content for message in request.messages)
                self.assertIn("主线路被人为切断", content)
        finally:
            await runtime.stop()

    async def test_role_update_preserves_history(self) -> None:
        """编辑角色并重建会话后仍应恢复已有历史。"""
        runtime = open_runtime(EXAMPLES / "story.json")
        await runtime.start()
        try:
            await runtime.submit("lin", "hello")
            await runtime.update_role("lin", {"persona": "新的记者人设"})
            exported = await runtime.export_state()
            self.assertEqual(runtime.project.role_map()["lin"].persona, "新的记者人设")
            self.assertTrue(exported["histories"]["lin"])
        finally:
            await runtime.stop()

    async def test_profile_switch_preserves_outputs(self) -> None:
        """切换策略应保留输出与运行状态。"""
        runtime = open_runtime(EXAMPLES / "story.json")
        await runtime.start()
        try:
            await runtime.submit("lin", "hello")
            await runtime.set_profile("reactive")
            snapshot = runtime.snapshot()
            self.assertEqual(snapshot["profile"]["name"], "reactive")
            self.assertEqual(len(snapshot["outputs"]), 1)
            self.assertTrue(snapshot["running"])
        finally:
            await runtime.stop()

    async def test_reset_clears_outputs_and_trace(self) -> None:
        """重置运行应清空输出、提交与事件记录。"""
        runtime = open_runtime(EXAMPLES / "story.json")
        await runtime.start()
        try:
            await runtime.submit("lin", "hello")
            await runtime.reset()
            snapshot = runtime.snapshot()
            self.assertEqual(snapshot["outputs"], [])
            self.assertEqual(snapshot["submissions"], [])
            self.assertEqual(snapshot["events"], [])
        finally:
            await runtime.stop()

    async def test_speech_profile_strips_mock_tool_calls(self) -> None:
        """纯说话模板应把 mock 的工具调用收敛为文本输出。"""
        data = make_template("game")
        data["profile"] = "speech"
        runtime = StudioRuntime(StudioProject.from_dict(data))
        await runtime.start()
        try:
            result = await runtime.submit("blacksmith", "看看周围")
            snapshot = runtime.snapshot()
            self.assertEqual(snapshot["outputs"][0]["action_type"], "Say")
            self.assertNotIn("tool_invoked", {event["name"] for event in result["events"]})
        finally:
            await runtime.stop()

    async def test_stop_failure_still_releases_session_handle(self) -> None:
        """底层停止失败后，运行时应回到可重新启动的停止态。"""
        runtime = open_runtime(EXAMPLES / "story.json")

        class BrokenSession:
            """模拟停止失败的游戏会话。"""

            async def stop(self) -> None:
                """抛出清理异常。"""
                raise RuntimeError("stop boom")

        runtime._session = BrokenSession()
        with self.assertRaisesRegex(RuntimeError, "stop boom"):
            await runtime.stop()
        self.assertFalse(runtime.running)

    async def test_unknown_audience_is_rejected(self) -> None:
        """未知受众应在提交前报错。"""
        runtime = open_runtime(EXAMPLES / "story.json")
        await runtime.start()
        try:
            with self.assertRaisesRegex(ValueError, "受众不存在"):
                await runtime.submit("missing", "hello")
        finally:
            await runtime.stop()


if __name__ == "__main__":
    unittest.main()
