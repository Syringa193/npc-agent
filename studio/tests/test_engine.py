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
        with self.assertRaisesRegex(ValueError, "目标不存在"):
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


class EditingTests(unittest.IsolatedAsyncioTestCase):
    """项目编辑：脚本步骤、事实、通道与场景的增删改。"""

    async def asyncSetUp(self) -> None:
        """启动标准故事项目。"""
        self.runtime = open_runtime(EXAMPLES / "story.json")
        await self.runtime.start()

    async def asyncTearDown(self) -> None:
        """停止运行时。"""
        await self.runtime.stop()

    async def test_script_step_crud_and_move(self) -> None:
        """脚本步骤可追加、替换、移动与删除。"""
        runtime = self.runtime
        original = len(runtime.project.script)
        await runtime.save_script_step(
            {"verb": "tell", "target": "lin", "text": "临时记录"}
        )
        self.assertEqual(len(runtime.project.script), original + 1)
        self.assertEqual(runtime.project.script[-1].verb, "tell")
        await runtime.save_script_step(
            {"verb": "ask", "target": "lin", "text": "改过的提问", "max_depth": 0},
            original,
        )
        self.assertEqual(runtime.project.script[original].verb, "ask")
        await runtime.move_script_step(original, -1)
        self.assertEqual(runtime.project.script[original - 1].verb, "ask")
        await runtime.delete_script_step(original - 1)
        self.assertEqual(len(runtime.project.script), original)

    async def test_fact_edits_refresh_live_ledger(self) -> None:
        """事实增删与知识持有者实时刷新，并被下一次上下文读取。"""
        runtime = self.runtime
        await runtime.save_fact(
            {
                "id": "fresh",
                "text": "钟楼二层藏着新的线索。",
                "known_by": ["lin"],
                "tags": ["evidence"],
            }
        )
        fact = next(
            item for item in runtime.snapshot()["facts"] if item["id"] == "fresh"
        )
        self.assertEqual(fact["holders"], ["lin"])
        await runtime.save_fact(
            {
                "id": "fresh",
                "text": "更新后的钟楼线索。",
                "known_by": ["lin"],
            }
        )
        fact = next(
            item for item in runtime.snapshot()["facts"] if item["id"] == "fresh"
        )
        self.assertEqual(fact["holders"], ["lin"])
        await runtime.submit("lin", "你还知道什么？", activation=Activation.FORCE)
        request = runtime.provider.requests[-1]
        content = "\n".join(message.content for message in request.messages)
        self.assertIn("更新后的钟楼线索", content)
        await runtime.delete_fact("fresh")
        self.assertFalse(
            any(
                item["id"] == "fresh"
                for item in runtime.snapshot()["facts"]
            )
        )
        with self.assertRaisesRegex(ValueError, "未知事实"):
            await runtime.delete_fact("cut_wire")

    async def test_announce_submit_keeps_verb_default_never(self) -> None:
        """未显式给 activation 时，announce 仍按动词默认只记录。"""
        runtime = self.runtime
        result = await runtime.submit("all", "钟声响了", verb="announce")
        self.assertEqual(runtime.snapshot()["outputs_total"], 0)
        self.assertEqual(
            result["submission"]["result_count"], len(runtime.project.roles)
        )

    async def test_channel_save_and_delete_update_project(self) -> None:
        """通道保存/删除更新项目，并拒绝自环。"""
        runtime = self.runtime
        await runtime.save_channel(
            {
                "source": "lin",
                "target": "zhou",
                "can_activate": False,
                "visible": False,
            }
        )
        channels = runtime.snapshot()["project"]["channels"]
        self.assertTrue(
            any(
                item["source"] == "lin" and item["target"] == "zhou"
                for item in channels
            )
        )
        await runtime.delete_channel("lin", "zhou")
        self.assertFalse(
            any(
                item["source"] == "lin" and item["target"] == "zhou"
                for item in runtime.snapshot()["project"]["channels"]
            )
        )
        with self.assertRaisesRegex(ValueError, "自身"):
            await runtime.save_channel({"source": "lin", "target": "lin"})

    async def test_role_create_and_delete(self) -> None:
        """新角色立刻可打开；未引用角色可删除，被引用角色拒绝删除。"""
        runtime = self.runtime
        await runtime.create_role(
            {
                "id": "observer",
                "name": "观察者",
                "persona": "安静地记录一切。",
                "goals": ["记录真相"],
            }
        )
        self.assertIn("observer", runtime.project.role_map())
        self.assertIsNotNone(runtime._session.get_role_view("observer"))
        runtime._adapter.role_views["observer"] = {"stale": True}
        await runtime.delete_role("observer")
        self.assertNotIn("observer", runtime.project.role_map())
        self.assertIsNone(runtime._session.get_role_view("observer"))
        self.assertNotIn("observer", runtime._adapter.role_views)
        with self.assertRaisesRegex(ValueError, "已存在于记录流"):
            await runtime.create_role({"id": "observer", "name": "再次观察"})
        with self.assertRaisesRegex(ValueError, "仍被引用"):
            await runtime.delete_role("lin")

    async def test_scene_records_world_event_history(self) -> None:
        """场景输入保持世界事件语义，而不是退化为普通消息。"""
        runtime = self.runtime
        await runtime.run_scene("chapter1")
        history = runtime._session.get_role_history("lin") or ()
        entry = next(
            (
                item
                for item in history
                if item.kind == "world_event"
                and "没有署名的信" in (item.payload or {}).get("text", "")
            ),
            None,
        )
        self.assertIsNotNone(entry)

    async def test_scene_delete_is_idempotent_only_once(self) -> None:
        """场景删除立即生效，重复删除明确失败。"""
        runtime = self.runtime
        await runtime.delete_scene("chapter1")
        self.assertNotIn(
            "chapter1",
            [scene.id for scene in runtime.project.scenes],
        )
        with self.assertRaisesRegex(ValueError, "场景不存在"):
            await runtime.delete_scene("chapter1")


class StateImportTests(unittest.IsolatedAsyncioTestCase):
    """整份状态导出/导入保留记录序号、历史、输出与知识。"""

    async def test_import_rejects_non_object_record_data(self) -> None:
        """导入记录的 data 必须是对象，避免重放阶段崩溃。"""
        runtime = open_runtime(EXAMPLES / "story.json")
        state = {
            "project": runtime.project.to_dict(),
            "records": {
                "session": [
                    {"seq": 1, "kind": "studio_reveal", "data": []}
                ]
            },
        }
        with self.assertRaisesRegex(ValueError, "data 必须是对象"):
            await runtime.import_state(state)

    async def test_export_import_restores_records_world_and_knowledge(self) -> None:
        """SQLite 存档导入后，提交、输出、历史与事实持有者保持一致。"""
        with tempfile.TemporaryDirectory() as source_dir:
            with tempfile.TemporaryDirectory() as target_dir:
                source = open_runtime(
                    EXAMPLES / "story.json", save_dir=source_dir
                )
                await source.start()
                try:
                    await source.submit(
                        "zhou", "hello", reveals=["cut_wire"]
                    )
                    payload = await source.export_state()
                finally:
                    await source.close()

                target = open_runtime(
                    EXAMPLES / "story.json", save_dir=target_dir
                )
                await target.start()
                try:
                    await target.import_state(payload)
                    snapshot = target.snapshot()
                    history = target._session.get_role_history("zhou")
                finally:
                    await target.close()

        self.assertEqual(snapshot["outputs_total"], 1)
        self.assertEqual(snapshot["submissions_total"], 1)
        self.assertEqual(snapshot["outputs"][0]["role_id"], "zhou")
        self.assertTrue(
            any(
                entry.kind == "speech"
                and "你终于来了" in entry.payload.get("text", "")
                for entry in history or ()
            )
        )
        cut_wire = next(
            item for item in snapshot["facts"] if item["id"] == "cut_wire"
        )
        self.assertEqual(sorted(cut_wire["holders"]), ["lin", "zhou"])


class StoryExampleTests(unittest.IsolatedAsyncioTestCase):
    """三个内置故事案例通过 Studio 高层动词完整回放。"""

    async def test_story_examples_run_end_to_end(self) -> None:
        """每个案例的步骤、输出与角色变化符合剧本设计。"""
        expected = {
            "greyhaven": (7, 5, 1),
            "whisper": (6, 3, 0),
            "council": (7, 2, 0),
        }
        for name, (steps, outputs, changes) in expected.items():
            runtime = open_runtime(EXAMPLES / f"{name}.json")
            await runtime.start()
            try:
                results = await runtime.run_script()
                snapshot = runtime.snapshot()
            finally:
                await runtime.stop()
            self.assertEqual(len(results), steps, name)
            self.assertEqual(snapshot["outputs_total"], outputs, name)
            self.assertEqual(snapshot["changes_total"], changes, name)
            self.assertEqual(snapshot["submissions_total"], steps, name)

    async def test_scene_depth_limit_stops_cascade(self) -> None:
        """场景自带传播深度时只运行参与者，不沿角色边继续级联。"""
        runtime = open_runtime(EXAMPLES / "greyhaven.json")
        await runtime.start()
        try:
            await runtime.run_scene("opening")
            snapshot = runtime.snapshot()
        finally:
            await runtime.stop()
        self.assertEqual(snapshot["outputs_total"], 2)
        self.assertEqual(
            {output["role_id"] for output in snapshot["outputs"]},
            {"mira", "bran"},
        )

    async def test_greyhaven_exposes_committed_role_change(self) -> None:
        """模型角色更新进入 InteractionResult.changes 并持久到 Studio 快照。"""
        runtime = open_runtime(EXAMPLES / "greyhaven.json")
        await runtime.start()
        try:
            results = await runtime.run_script()
            oren = results[4]["results"][0]
            self.assertEqual(oren["role_id"], "oren")
            self.assertEqual(oren["changes"][0]["field"], "card")
            self.assertTrue(oren["changes"][0]["accepted"])
            snapshot = runtime.snapshot()
        finally:
            await runtime.stop()
        self.assertEqual(snapshot["changes"][0]["role_id"], "oren")
        self.assertIn("mood", snapshot["changes"][0]["value"]["data"])

    async def test_whisper_hides_speaker_in_listener_history(self) -> None:
        """悄悄话投递后，听众历史只保留匿名来源。"""
        runtime = open_runtime(EXAMPLES / "whisper.json")
        await runtime.start()
        try:
            await runtime.run_script()
            history = runtime._session.get_role_history("lin")
        finally:
            await runtime.stop()
        entry = next(
            item
            for item in history
            if "别告诉" in (item.payload or {}).get("text", "")
        )
        self.assertIsNone(entry.source_id)
        self.assertIn("有人", entry.payload["text"])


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
