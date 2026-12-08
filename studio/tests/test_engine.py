"""Studio 独立运行时测试。"""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from conversation.role.store.record_store import MemoryRecordStore
from conversation.role.types import LLMRequest, LLMResponse, to_jsonable
from conversation.types import Activation
from studio.engine import StudioRuntime, open_runtime
from studio.game import StudioAdapter
from studio.project import StudioProject, load_project, save_project
from studio.providers import ConfiguredProvider
from studio.records import EVENT_WINDOW
from studio.templates import make_template

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


class GatedProvider:
    """阻塞到测试放行的 provider，用于制造在途回合。"""

    def __init__(self) -> None:
        """初始化开始与放行信号。"""
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """通知测试已开始生成，等待放行后返回合法响应。"""
        self.started.set()
        await self.release.wait()
        return LLMResponse(text='{"say":"收到。","actions":[]}', model="gated")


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
    """混合角色视图的公开投影。"""

    def test_flat_view_filters_private_slots(self):
        """公开视图只保留平面字段，私有事实槽不进入公开数据。"""
        adapter = StudioAdapter(
            role_views={
                "lin": {
                    "location": "square",
                    "_memory": {"mood": {"value": "calm"}},
                    "secrets": [{"text": "secret"}],
                    "events": [{"text": "hidden"}],
                    "summaries": [{"text": "hidden"}],
                }
            }
        )
        public = adapter.get_role_view("lin")
        self.assertEqual(public.data, {"location": "square"})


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


class StudioRedactionTests(unittest.TestCase):
    """Studio 快照不把敏感字段与秘密文本带给 UI。"""

    def test_snapshot_redacts_project_secrets(self) -> None:
        """角色 data 中的 secrets 字段不会出现在快照字符串中。"""
        data = make_template("game")
        data["roles"][0]["data"] = {"secrets": ["塔钥匙"]}
        runtime = StudioRuntime(StudioProject.from_dict(data))
        serialized = json.dumps(runtime.snapshot(), ensure_ascii=False)
        self.assertNotIn("塔钥匙", serialized)
        self.assertIn("[redacted]", serialized)


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    """验证装配、提交、事实揭示、策略切换与状态导出。"""

    async def asyncSetUp(self) -> None:
        """为使用标准故事项目的用例启动独立运行时与存档目录。"""
        self._temp_dir = tempfile.TemporaryDirectory()
        self.runtime = open_runtime(
            EXAMPLES / "story.json", save_dir=self._temp_dir.name
        )
        await self.runtime.start()

    async def asyncTearDown(self) -> None:
        """关闭标准运行时并释放临时目录。"""
        try:
            await self.runtime.close()
        finally:
            self._temp_dir.cleanup()

    async def test_speech_submission_records_text_only(self) -> None:
        """纯说话项目只产生 Say 输出并记录完整事件链。"""
        runtime = self.runtime
        result = await runtime.submit("lin", "hello")
        snapshot = runtime.snapshot()
        self.assertEqual(result["submission"]["status"], "completed")
        self.assertEqual(len(snapshot["outputs"]), 1)
        self.assertEqual(snapshot["outputs"][0]["action_type"], "Say")
        self.assertEqual(len(snapshot["steps"]), 1)
        self.assertEqual(snapshot["steps"][0]["role_id"], "lin")
        self.assertEqual(snapshot["steps"][0]["step_index"], 0)
        self.assertEqual(
            snapshot["steps"][0]["say"],
            "你终于来了。我一直担心那封信根本到不了你手上。",
        )
        event_names = {event["name"] for event in result["events"]}
        self.assertIn("turn_completed", event_names)
        self.assertIn("action_result", event_names)
        self.assertNotIn("output_dispatch_failed", event_names)
        self.assertNotIn("compensation_needed", event_names)
        self.assertEqual(len(runtime.provider.requests), 1)
        self.assertEqual(snapshot["submissions_total"], 1)
        self.assertEqual(snapshot["submissions"][0]["status"], "completed")

    async def test_project_skills_keep_role_scopes_separate(self) -> None:
        """一个角色省略 names 不会把其他角色的受限技能集合并集化。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("negotiation", "lorekeeping"):
                path = root / name
                path.mkdir()
                (path / "SKILL.md").write_text(
                    "---\n"
                    f"name: {name}\n"
                    f"description: {name}\n"
                    "---\n"
                    f"{name} 正文\n",
                    encoding="utf-8",
                )
            data = make_template("game")
            data["roles"][0]["plugin_config"]["skills"] = {
                "roots": [str(root)],
                "names": "negotiation",
            }
            data["roles"][1]["plugin_config"]["skills"] = {
                "roots": [str(root)],
            }
            runtime = StudioRuntime(StudioProject.from_dict(data))
            await runtime.start()
            try:
                skills = runtime._skills
                self.assertIsNotNone(skills)
                assert skills is not None
                self.assertEqual(
                    [meta.name for meta in skills.runtime.available("blacksmith")],
                    ["negotiation"],
                )
                self.assertEqual(
                    [meta.name for meta in skills.runtime.available("elder")],
                    ["lorekeeping", "negotiation"],
                )
            finally:
                await runtime.stop()

    async def test_relative_skill_root_uses_project_directory(self) -> None:
        """项目中的相对技能目录以项目文件所在目录为基准。"""
        with tempfile.TemporaryDirectory() as directory:
            project_dir = Path(directory)
            skill_dir = project_dir / "skills" / "negotiation"
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text(
                "---\n"
                "name: negotiation\n"
                "description: 谈判技巧\n"
                "---\n"
                "先听后说。\n",
                encoding="utf-8",
            )
            data = make_template("game")
            data["roles"][0]["plugin_config"]["skills"] = {
                "roots": ["skills"],
                "names": ["negotiation"],
            }
            path = project_dir / "project.json"
            save_project(StudioProject.from_dict(data), path)
            runtime = open_runtime(path)
            await runtime.start()
            try:
                skills = runtime._skills
                self.assertIsNotNone(skills)
                assert skills is not None
                self.assertEqual(
                    skills.catalog.roots[0],
                    (project_dir / "skills").resolve(),
                )
                self.assertEqual(
                    skills.runtime.available("blacksmith")[0].name,
                    "negotiation",
                )
            finally:
                await runtime.stop()

    async def test_project_skills_load_body_on_demand(self) -> None:
        """角色配置里的技能在调用 read_skill 后进入下一请求。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            skill = root / "negotiation"
            skill.mkdir()
            (skill / "SKILL.md").write_text(
                "---\n"
                "name: negotiation\n"
                "description: 谈判技巧\n"
                "allowed-tools: [read_skill]\n"
                "---\n"
                "先让对方说出底线。\n",
                encoding="utf-8",
            )
            data = make_template("game")
            data["provider"] = {
                "kind": "scripted",
                "responses": [
                    json.dumps(
                        {
                            "say": None,
                            "actions": [],
                            "tools": [
                                {
                                    "name": "read_skill",
                                    "arguments": {"name": "negotiation"},
                                }
                            ],
                        },
                        ensure_ascii=False,
                    ),
                    json.dumps(
                        {"say": "好，我们谈谈。", "actions": []},
                        ensure_ascii=False,
                    ),
                ],
            }
            role = data["roles"][0]
            role["tools"] = {"allowed": ["read_skill"]}
            role["plugin_config"]["skills"] = {
                "roots": [str(root)],
                "names": ["negotiation"],
            }
            runtime = StudioRuntime(StudioProject.from_dict(data))
            await runtime.start()
            try:
                result = await runtime.submit(
                    "blacksmith",
                    "帮我谈判",
                    activation=Activation.FORCE,
                )
                requests = list(runtime.provider.requests)
            finally:
                await runtime.stop()
            self.assertEqual(result["submission"]["status"], "completed")
            self.assertGreaterEqual(len(requests), 2)
            first = "\n".join(
                message.content for message in requests[0].messages
            )
            second = "\n".join(
                message.content for message in requests[1].messages
            )
            self.assertNotIn("[技能说明：negotiation]", first)
            self.assertIn("[技能说明：negotiation]", second)
            self.assertIn("先让对方说出底线", second)

    async def test_scene_reveals_fact_before_context(self) -> None:
        """场景揭示应在生成上下文前更新知识持有者。"""
        runtime = self.runtime
        await runtime.run_scene("chapter2")
        fact = next(item for item in runtime.snapshot()["facts"] if item["id"] == "cut_wire")
        self.assertIn("lin", fact["holders"])
        self.assertIn("zhou", fact["holders"])
        self.assertTrue(runtime.provider.requests)
        for request in runtime.provider.requests:
            content = "\n".join(message.content for message in request.messages)
            self.assertIn("主线路被人为切断", content)

    async def test_role_update_preserves_history(self) -> None:
        """编辑角色并重建会话后仍应恢复已有历史。"""
        runtime = self.runtime
        await runtime.submit("lin", "hello")
        await runtime.update_role("lin", {"persona": "新的记者人设"})
        exported = await runtime.export_state()
        self.assertEqual(runtime.project.role_map()["lin"].persona, "新的记者人设")
        self.assertTrue(exported["records"]["lin"])

    async def test_records_restore_submissions_and_outputs_on_restart(self) -> None:
        """同一记录目录重启后恢复提交摘要与输出投影。"""
        with tempfile.TemporaryDirectory() as directory:
            first = open_runtime(EXAMPLES / "story.json", save_dir=directory)
            await first.start()
            await first.submit("lin", "hello")
            await first.close()

            second = open_runtime(EXAMPLES / "story.json", save_dir=directory)
            await second.start()
            try:
                snapshot = second.snapshot()
                self.assertTrue(snapshot["outputs"])
                self.assertTrue(snapshot["submissions"])
                self.assertEqual(snapshot["submissions"][0]["status"], "completed")
            finally:
                await second.close()

    async def test_role_dictionary_updates_merge_project_and_live_card(self) -> None:
        """字典字段更新在项目定义与活角色卡之间保持相同合并语义。"""
        runtime = self.runtime
        before = runtime.project.role_map()["lin"].data
        await runtime.update_role("lin", {"data": {"review_key": "new"}})
        self.assertEqual(
            runtime.project.role_map()["lin"].data["review_key"], "new"
        )
        for key, value in before.items():
            self.assertEqual(runtime.project.role_map()["lin"].data[key], value)
        card = runtime._session.get_role_view("lin").card
        self.assertEqual(card.data["review_key"], "new")

    async def test_profile_switch_preserves_outputs(self) -> None:
        """切换策略应保留输出与运行状态。"""
        runtime = self.runtime
        await runtime.submit("lin", "hello")
        await runtime.set_profile("reactive")
        snapshot = runtime.snapshot()
        self.assertEqual(snapshot["profile"]["name"], "reactive")
        self.assertEqual(len(snapshot["outputs"]), 1)
        self.assertTrue(snapshot["running"])

    async def test_reset_clears_outputs_and_trace(self) -> None:
        """重置运行应清空输出、提交与事件记录。"""
        runtime = self.runtime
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
        runtime = self.runtime
        with self.assertRaisesRegex(ValueError, "受众不存在"):
            await runtime.submit("missing", "hello")

    async def test_unknown_reveal_does_not_partially_apply_other_facts(self) -> None:
        """一次提交包含未知事实时，已知事实也不会被提前写入台账。"""
        runtime = self.runtime
        before = next(
            fact
            for fact in runtime.snapshot()["facts"]
            if fact["id"] == "cut_wire"
        )["holders"]
        with self.assertRaisesRegex(ValueError, "事实不存在"):
            await runtime.submit(
                "lin",
                "hello",
                reveals=["cut_wire", "missing"],
            )
        after = next(
            fact
            for fact in runtime.snapshot()["facts"]
            if fact["id"] == "cut_wire"
        )["holders"]
        self.assertEqual(after, before)

    async def test_submit_results_and_events_redact_project_secrets(self) -> None:
        """提交返回值中的结果与事件不泄露项目 secrets 值。"""
        data = make_template("game")
        data["provider"] = {
            "kind": "scripted",
            "responses": [
                json.dumps(
                    {"say": "塔钥匙在钟楼", "actions": []},
                    ensure_ascii=False,
                )
            ],
        }
        data["roles"][0]["data"] = {"secrets": ["塔钥匙"]}
        runtime = StudioRuntime(StudioProject.from_dict(data))
        await runtime.start()
        try:
            result = await runtime.submit(
                "blacksmith", "给我一个提示", activation=Activation.FORCE
            )
        finally:
            await runtime.stop()
        serialized = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("塔钥匙", serialized)
        self.assertIn("[redacted]", serialized)


class FactReplayTests(unittest.IsolatedAsyncioTestCase):
    """事实揭示在实时与重启重放之间保持一致。"""

    async def test_reveal_holder_differs_from_audience_survives_restart(self) -> None:
        """揭示对象与受众不同时，重启仍按揭示记录恢复知识。"""
        with tempfile.TemporaryDirectory() as directory:
            first = open_runtime(EXAMPLES / "story.json", save_dir=directory)
            await first.start()
            try:
                await first.submit("zhou", "hello", reveals=["cut_wire"])
                self.assertEqual(_holders(first, "cut_wire"), ["lin", "zhou"])
                await first.submit("zhou", "again", reveals=["cut_wire"])
                names = [event["name"] for event in first.snapshot()["events"]]
                self.assertEqual(names.count("studio_reveal"), 1)
            finally:
                await first.close()

            second = open_runtime(EXAMPLES / "story.json", save_dir=directory)
            try:
                self.assertEqual(_holders(second, "cut_wire"), ["lin", "zhou"])
            finally:
                await second.close()


class MutationLockTests(unittest.IsolatedAsyncioTestCase):
    """写操作串行：策略切换不会打断在途提交。"""

    async def test_profile_switch_waits_for_running_submission(self) -> None:
        """提交持锁期间，切换策略必须等待而不是重启会话。"""
        gate = GatedProvider()
        runtime = open_runtime(EXAMPLES / "story.json")
        with mock.patch("studio.assembly.build_provider", return_value=gate):
            await runtime.start()
        try:
            session = runtime._session
            submit_task = asyncio.create_task(runtime.submit("lin", "hello"))
            await asyncio.wait_for(gate.started.wait(), timeout=5)
            profile_task = asyncio.create_task(runtime.set_profile("reactive"))
            await asyncio.sleep(0.05)
            self.assertFalse(profile_task.done())
            self.assertIs(runtime._session, session)
            gate.release.set()
            result = await asyncio.wait_for(submit_task, timeout=5)
            await asyncio.wait_for(profile_task, timeout=5)
            self.assertEqual(result["submission"]["status"], "completed")
            self.assertEqual(runtime.project.profile, "reactive")
            self.assertIsNot(runtime._session, session)
        finally:
            gate.release.set()
            await runtime.stop()

    async def test_locked_snapshot_waits_for_running_submission(self) -> None:
        """跨线程读取快照必须等待在途提交，避免读到半更新状态。"""
        gate = GatedProvider()
        runtime = open_runtime(EXAMPLES / "story.json")
        with mock.patch("studio.assembly.build_provider", return_value=gate):
            await runtime.start()
        try:
            submit_task = asyncio.create_task(runtime.submit("lin", "hello"))
            await asyncio.wait_for(gate.started.wait(), timeout=5)
            snapshot_task = asyncio.create_task(runtime.snapshot_locked())
            await asyncio.sleep(0.05)
            self.assertFalse(snapshot_task.done())
            gate.release.set()
            await asyncio.wait_for(submit_task, timeout=5)
            snapshot = await asyncio.wait_for(snapshot_task, timeout=5)
            self.assertEqual(snapshot["submissions_total"], 1)
            self.assertEqual(snapshot["submissions"][0]["status"], "completed")
        finally:
            gate.release.set()
            await runtime.stop()


class RoleEditTests(unittest.IsolatedAsyncioTestCase):
    """角色编辑热更新：不重建会话，项目保持脏标记。"""

    async def test_content_and_config_updates_apply_without_rebuild(self) -> None:
        """内容与配置更新都即时写入活角色，会话对象保持不变。"""
        runtime = open_runtime(EXAMPLES / "story.json")
        await runtime.start()
        try:
            session = runtime._session
            await runtime.update_role(
                "lin",
                {"persona": "新的记者人设", "data": {"review_key": "new"}},
            )
            self.assertIs(runtime._session, session)
            self.assertTrue(runtime.snapshot()["project_dirty"])
            view = runtime._session.get_role_view("lin")
            self.assertEqual(view.card.persona, "新的记者人设")
            self.assertEqual(view.card.data["review_key"], "new")
            await runtime.update_role("lin", {"context": {"history_window": 5}})
            self.assertIs(runtime._session, session)
            view = runtime._session.get_role_view("lin")
            self.assertEqual(view.configs["context"]["history_window"], 5)
        finally:
            await runtime.stop()


class PersistenceTests(unittest.IsolatedAsyncioTestCase):
    """显式保存：编辑只改内存，保存才写文件并清除脏标记。"""

    async def test_explicit_save_persists_edits_and_clears_dirty(self) -> None:
        """未保存前文件不变；保存后重新加载可见编辑。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "project.json"
            shutil.copy(EXAMPLES / "story.json", path)
            runtime = open_runtime(path)
            await runtime.start()
            try:
                self.assertFalse(runtime.snapshot()["project_dirty"])
                await runtime.update_role("lin", {"persona": "未保存的人设"})
                self.assertTrue(runtime.snapshot()["project_dirty"])
                self.assertNotEqual(
                    load_project(path).role_map()["lin"].persona,
                    "未保存的人设",
                )
                await runtime.save()
                self.assertFalse(runtime.snapshot()["project_dirty"])
                self.assertEqual(
                    load_project(path).role_map()["lin"].persona,
                    "未保存的人设",
                )
            finally:
                await runtime.stop()

    async def test_restart_keeps_project_as_card_authority(self):
        """未保存的角色编辑只活在记录里，重启后项目文件重新成为权威。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "project.json"
            shutil.copy(EXAMPLES / "story.json", path)
            first = open_runtime(path, save_dir=directory)
            await first.start()
            try:
                await first.update_role("lin", {"persona": "未保存的人设"})
            finally:
                await first.close()

            second = open_runtime(path, save_dir=directory)
            await second.start()
            try:
                project_persona = second.project.role_map()["lin"].persona
                view = second._session.get_role_view("lin")
                self.assertEqual(view.card.persona, project_persona)
                self.assertNotEqual(project_persona, "未保存的人设")
                self.assertFalse(second.snapshot()["project_dirty"])
            finally:
                await second.close()


class SnapshotWindowTests(unittest.TestCase):
    """快照只返回有界事件窗口，同时报告总数。"""

    def test_event_window_is_bounded_with_total(self) -> None:
        """超过窗口的历史记录不进入快照，但总数不丢失。"""
        runtime = StudioRuntime(
            StudioProject.from_dict(make_template("game"))
        )
        for index in range(EVENT_WINDOW + 100):
            runtime._store.append("dummy", {"index": index})
        snapshot = runtime.snapshot()
        self.assertEqual(snapshot["events_total"], EVENT_WINDOW + 100)
        self.assertEqual(len(snapshot["events"]), EVENT_WINDOW)
        self.assertEqual(
            snapshot["events"][-1]["data"]["index"], EVENT_WINDOW + 99
        )

    def test_record_projection_reuses_cache_until_records_change(self) -> None:
        """无新记录时复用投影；追加记录后重新构建。"""
        runtime = StudioRuntime(
            StudioProject.from_dict(make_template("game"))
        )
        runtime.snapshot()
        first = runtime._snapshot_projection
        runtime.snapshot()
        self.assertIs(runtime._snapshot_projection, first)
        runtime._store.append("dummy", {"index": 0})
        runtime.snapshot()
        self.assertIsNot(runtime._snapshot_projection, first)


def _holders(runtime: StudioRuntime, fact_id: str) -> list[str]:
    """从快照读取一条事实的持有者。"""
    return next(
        item["holders"]
        for item in runtime.snapshot()["facts"]
        if item["id"] == fact_id
    )


if __name__ == "__main__":
    unittest.main()
