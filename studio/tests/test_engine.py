"""Studio 独立运行时测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from conversation.role.store.record_store import MemoryRecordStore
from conversation.role.types import LLMRequest, LLMResponse
from studio.project import StudioProject
from studio.engine import StudioRuntime, open_runtime
from studio.game import StudioAdapter
from studio.recorder import to_jsonable
from studio.providers import ConfiguredProvider
from studio.templates import make_template

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


class MemoryRecordStoreTests(unittest.TestCase):
    """内存记录存储的顺序与复制隔离。"""

    def test_append_and_read_are_deep_copies(self):
        """保存和读取都不会共享嵌套 data。"""
        store = MemoryRecordStore()
        data = {"nested": {"value": 1}}
        record = store.append("custom", data)
        data["nested"]["value"] = 2
        loaded = store.read()
        self.assertEqual(record.seq, 1)
        self.assertEqual(loaded[0].data["nested"]["value"], 1)
        loaded[0].data["nested"]["value"] = 3
        self.assertEqual(store.read()[0].data["nested"]["value"], 1)


class StudioAdapterViewTests(unittest.TestCase):
    """混合角色视图的公开投影与私有记忆上下文。"""

    def test_mixed_view_merges_fields_and_filters_secrets(self):
        """平面字段与 _memory 合并，秘密只进入显式记忆上下文。"""
        adapter = StudioAdapter(
            role_views={
                "lin": {
                    "location": "square",
                    "_memory": {
                        "mood": {"value": "calm"},
                        "secrets": [{"text": "secret"}],
                    },
                }
            }
        )
        public = adapter.get_role_view("lin")
        self.assertEqual(public.data["location"], "square")
        self.assertEqual(public.data["mood"], {"value": "calm"})
        self.assertNotIn("secrets", public.data)
        self.assertIn("secrets", adapter.memory_view("lin"))


class JsonableTests(unittest.TestCase):
    """记录投影保持 JSON 形状与副本隔离。"""

    def test_nested_values_are_converted_without_mutation(self):
        """元组与自定义对象转成 JSON 值，原对象不被修改。"""
        value = {"nested": (1, 2)}
        projected = to_jsonable(value)
        self.assertEqual(projected, {"nested": [1, 2]})
        projected["nested"].append(3)
        self.assertEqual(value, {"nested": (1, 2)})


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
            self.assertIn("action_result", event_names)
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
            self.assertTrue(exported["records"]["lin"])
        finally:
            await runtime.stop()

    async def test_records_restore_submissions_and_outputs_on_restart(self) -> None:
        """同一记录目录重启后恢复提交摘要与输出投影。"""
        with tempfile.TemporaryDirectory() as directory:
            first = open_runtime(EXAMPLES / "story.json", save_dir=directory)
            await first.start()
            await first.submit("lin", "hello")
            await first.stop()

            second = open_runtime(EXAMPLES / "story.json", save_dir=directory)
            await second.start()
            try:
                snapshot = second.snapshot()
                self.assertTrue(snapshot["outputs"])
                self.assertTrue(snapshot["submissions"])
                self.assertEqual(snapshot["submissions"][0]["status"], "completed")
            finally:
                await second.stop()

    async def test_role_dictionary_updates_merge_project_and_live_card(self) -> None:
        """字典字段更新在项目定义与活角色卡之间保持相同合并语义。"""
        runtime = open_runtime(EXAMPLES / "story.json")
        await runtime.start()
        try:
            before = runtime.project.role_map()["lin"].data
            await runtime.update_role("lin", {"data": {"review_key": "new"}})
            self.assertEqual(
                runtime.project.role_map()["lin"].data["review_key"], "new"
            )
            for key, value in before.items():
                self.assertEqual(runtime.project.role_map()["lin"].data[key], value)
            card = runtime._session.get_role_view("lin").card
            self.assertEqual(card.data["review_key"], "new")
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
            self.assertTrue(
                snapshot["events"]
                and all(
                    event["name"] == "role_opened"
                    for event in snapshot["events"]
                )
            )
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
