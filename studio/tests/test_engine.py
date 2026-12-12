"""Studio 独立运行时测试。"""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pipeline import (
    Activation,
    LLMRequest,
    LLMResponse,
    Message,
    open_record_store,
    to_jsonable,
)
from studio.engine import StudioRuntime, open_runtime
from studio.game import StudioAdapter
from studio.project import StudioProject, load_project, save_project
from studio.providers import ConfiguredProvider, ScriptedProvider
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
        store = open_record_store("memory")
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


class ScriptedProviderTests(unittest.IsolatedAsyncioTestCase):
    """固定脚本按角色维护独立游标，共享行作为兜底。"""

    async def test_role_lines_do_not_share_cursor(self) -> None:
        """不同角色各自推进，未标注角色的行进入共享序列。"""
        provider = ScriptedProvider(
            (
                "米拉 | 米拉第一句",
                "布兰 | 布兰第一句",
                "米拉 | 米拉第二句",
                "共享一句",
            ),
            role_names={"mira": "米拉", "bran": "布兰"},
        )

        def request(name: str) -> LLMRequest:
            """构造带角色卡名字的系统消息请求。"""
            return LLMRequest(
                messages=[Message("system", f"名字：{name}")]
            )

        async def say(name: str) -> str:
            """取该角色下一句台词。"""
            response = await provider.complete(request(name))
            return json.loads(response.text)["say"]

        self.assertEqual(await say("米拉"), "米拉第一句")
        self.assertEqual(await say("布兰"), "布兰第一句")
        self.assertEqual(await say("米拉"), "米拉第二句")
        self.assertEqual(await say("陌生人"), "共享一句")

    async def test_role_id_prefix_matches_role_queue(self) -> None:
        """台词行也可直接用角色 id 标注，并映射到该角色的显示名队列。"""
        provider = ScriptedProvider(
            ("mira | 米拉台词", "bran | 布兰台词"),
            role_names={"mira": "米拉", "bran": "布兰"},
        )
        mirab = await provider.complete(
            LLMRequest(messages=[Message("system", "名字：米拉")])
        )
        bran = await provider.complete(
            LLMRequest(messages=[Message("system", "名字：布兰")])
        )
        self.assertEqual(json.loads(mirab.text)["say"], "米拉台词")
        self.assertEqual(json.loads(bran.text)["say"], "布兰台词")

    def test_duplicate_display_names_are_rejected(self) -> None:
        """两个角色显示名相同时无法按名字路由，装配期直接拒绝。"""
        with self.assertRaisesRegex(ValueError, "显示名.*重复"):
            ScriptedProvider(
                ("甲 | 一句", "乙 | 另一句"),
                role_names={"a": "甲", "b": "甲"},
            )

    def test_display_name_conflicting_with_other_role_id_is_rejected(self) -> None:
        """显示名与其他角色 id 相同时前缀含义不唯一，装配期直接拒绝。"""
        with self.assertRaisesRegex(ValueError, "与角色 id 冲突"):
            ScriptedProvider(
                ("b | 一句",),
                role_names={"a": "b", "b": "布兰"},
            )


class EmptyProjectTests(unittest.IsolatedAsyncioTestCase):
    """空白项目可以从零角色启动，并允许删回空项目。"""

    async def test_empty_project_starts_and_allows_role_lifecycle(self) -> None:
        """零角色零场景的项目可打开；添加后再删除角色仍保持可运行。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "project.json"
            path.write_text(
                json.dumps(make_template("blank"), ensure_ascii=False),
                encoding="utf-8",
            )
            runtime = open_runtime(path, save_dir=directory)
            await runtime.start()
            try:
                snapshot = runtime.snapshot()
                self.assertEqual(snapshot["project"]["roles"], [])
                self.assertEqual(snapshot["story_state"]["total"], 0)
                await runtime.create_role({"id": "hero", "name": "主角"})
                self.assertIn("hero", runtime.project.role_map())
                await runtime.delete_role("hero")
                self.assertEqual(runtime.project.roles, ())
                self.assertTrue(runtime.running)
            finally:
                await runtime.close()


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
            "信不是我寄的。但信里说的线路，我确实在灯塔见过。",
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
        await runtime.run_event("chapter2")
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
            snapshot["trace"]
            and all(
                event["name"] == "role_opened"
                for event in snapshot["trace"]
            )
        )

    async def test_mock_provider_varies_reply_by_role(self) -> None:
        """mock 台词带角色名与稳定变体，便于确认链路投递到了谁。"""
        runtime = StudioRuntime(
            StudioProject.from_dict(make_template("game"))
        )
        await runtime.start()
        try:
            await runtime.submit("blacksmith", "风车修好了吗？")
            await runtime.submit("elder", "风车修好了吗？")
            snapshot = runtime.snapshot()
            outputs = [
                output
                for output in snapshot["outputs"]
                if output["action_type"] == "Say"
            ]
            by_role = {output["role_id"]: output["text"] for output in outputs}
            self.assertIn("铁匠罗恩", by_role["blacksmith"])
            self.assertIn("村长艾琳", by_role["elder"])
            self.assertNotEqual(
                by_role["blacksmith"], by_role["elder"]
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

    async def test_event_scene_story_crud_and_guards(self) -> None:
        """事件、场景与故事树可编辑，引用中的对象不能被删除。"""
        runtime = self.runtime
        await runtime.save_event(
            {
                "id": "storm",
                "name": "风暴",
                "kind": "weather",
                "text": "风暴抵达雾港。",
                "activation": "never",
            }
        )
        self.assertIn("storm", runtime.project.event_map())
        await runtime.save_scene(
            {
                "id": "scene_a",
                "name": "测试场景",
                "participants": ["lin", "zhou"],
                "rounds": [
                    {
                        "label": "测试回合",
                        "beats": [
                            {
                                "verb": "ask",
                                "target": "lin",
                                "text": "你听见了吗？",
                            },
                            {"verb": "environment", "event_id": "storm"},
                        ],
                    }
                ],
                "end_when": [],
                "reveals": [],
            }
        )
        scene = runtime.project.scene_map()["scene_a"]
        self.assertEqual(len(scene.rounds), 1)
        self.assertEqual(len(scene.rounds[0].beats), 2)
        self.assertEqual(scene.rounds[0].beats[1].event_id, "storm")
        await runtime.save_story_tree(
            {
                "root_id": "root",
                "nodes": [
                    {"id": "root", "scene_id": "scene_a", "note": ""},
                    {"id": "leaf", "scene_id": "main", "note": ""},
                ],
                "edges": [
                    {
                        "id": "edge-1",
                        "source": "root",
                        "target": "leaf",
                        "label": "继续",
                        "data": {},
                    }
                ],
            }
        )
        self.assertEqual(len(runtime.project.story_tree.nodes), 2)
        state = runtime.snapshot()["story_state"]
        self.assertEqual(state["current_node"], "root")
        result = await runtime.run_story_step()
        self.assertEqual(result["submission"]["audience"], "ask → lin")
        state = runtime.snapshot()["story_state"]
        self.assertEqual(state["round_cursor"], 0)
        self.assertEqual(state["beat_cursor"], 1)
        self.assertEqual(state["current_node"], "root")
        result = await runtime.run_story_step()
        self.assertEqual(result["submission"]["audience"], "event → storm")
        state = runtime.snapshot()["story_state"]
        self.assertEqual(state["current_node"], "leaf")
        self.assertEqual(state["path"], ["root", "leaf"])
        with self.assertRaisesRegex(ValueError, "仍被引用"):
            await runtime.delete_event("storm")
        with self.assertRaisesRegex(ValueError, "仍被引用"):
            await runtime.delete_scene("scene_a")
        await runtime.save_story_tree(
            {"root_id": "", "nodes": [], "edges": []}
        )
        await runtime.delete_scene("scene_a")
        await runtime.delete_event("storm")
        self.assertNotIn("storm", runtime.project.event_map())
        self.assertNotIn("scene_a", runtime.project.scene_map())

    async def test_preview_runs_do_not_move_story_cursor(self) -> None:
        """事件、整场与单拍预览只追加运行结果，不推进故事树游标。"""
        runtime = self.runtime
        before = runtime.snapshot()["story_state"]
        await runtime.run_event("chapter1")
        await runtime.run_scene("main")
        await runtime.run_scene_beat("main", 0, 0)
        after = runtime.snapshot()["story_state"]
        for field in (
            "path",
            "current_node",
            "round_cursor",
            "beat_cursor",
            "beats_done",
        ):
            self.assertEqual(after[field], before[field], field)

    async def test_finished_story_exposes_last_beat_for_rerun(self) -> None:
        """叶子结束保留最后执行的节拍，重跑预览不回滚结局。"""
        runtime = self.runtime
        await runtime.save_scene(
            {
                "id": "single",
                "name": "单拍场景",
                "participants": ["lin"],
                "rounds": [
                    {
                        "label": "",
                        "beats": [
                            {
                                "verb": "ask",
                                "target": "lin",
                                "text": "最后一拍",
                            }
                        ],
                    }
                ],
                "end_when": [],
                "reveals": [],
            }
        )
        await runtime.save_story_tree(
            {
                "root_id": "only",
                "nodes": [{"id": "only", "scene_id": "single"}],
                "edges": [],
            }
        )
        await runtime.run_story_step()
        state = runtime.snapshot()["story_state"]
        self.assertTrue(state["finished"])
        self.assertEqual(
            state["last_beat"],
            {"scene_id": "single", "round_index": 0, "beat_index": 0},
        )
        await runtime.run_scene_beat("single", 0, 0)
        after = runtime.snapshot()["story_state"]
        self.assertTrue(after["finished"])
        self.assertEqual(after["last_beat"], state["last_beat"])

    async def test_story_tree_zero_beats_branch_and_leaf(self) -> None:
        """零节拍场景直接完成，多出边等待选择，叶子结束整棵树。"""
        runtime = self.runtime
        await runtime.save_scene(
            {
                "id": "empty_scene",
                "name": "空场景",
                "participants": [],
                "rounds": [],
                "end_when": [],
                "reveals": [],
            }
        )
        await runtime.save_story_tree(
            {
                "root_id": "root",
                "nodes": [
                    {
                        "id": "root",
                        "scene_id": "empty_scene",
                        "act": "第一幕",
                        "chapter": "序章",
                    },
                    {
                        "id": "left",
                        "scene_id": "empty_scene",
                        "act": "第二幕",
                        "chapter": "左线",
                    },
                    {
                        "id": "right",
                        "scene_id": "empty_scene",
                        "act": "第二幕",
                        "chapter": "右线",
                    },
                ],
                "edges": [
                    {
                        "id": "edge-left",
                        "source": "root",
                        "target": "left",
                        "label": "向左",
                        "data": {},
                    },
                    {
                        "id": "edge-right",
                        "source": "root",
                        "target": "right",
                        "label": "向右",
                        "data": {},
                    },
                ],
            }
        )
        result = await runtime.run_story_step()
        self.assertIsNone(result["submission"])
        state = runtime.snapshot()["story_state"]
        self.assertTrue(state["awaiting_branch"])
        self.assertEqual(state["current_node"], "root")
        root_node = next(item for item in state["nodes"] if item["id"] == "root")
        self.assertEqual(
            (root_node["act"], root_node["chapter"]), ("第一幕", "序章")
        )
        saved_root = runtime.snapshot()["project"]["story_tree"]["nodes"][0]
        self.assertEqual(
            (saved_root["act"], saved_root["chapter"]), ("第一幕", "序章")
        )
        self.assertEqual(
            {item["label"] for item in state["branches"]},
            {"向左", "向右"},
        )
        with self.assertRaisesRegex(ValueError, "请先选择分支"):
            await runtime.run_story_step()
        with self.assertRaisesRegex(ValueError, "分支不存在"):
            await runtime.choose_branch("missing")
        state = await runtime.choose_branch("edge-left")
        self.assertEqual(state["path"], ["root", "left"])
        self.assertEqual(state["current_node"], "left")
        self.assertEqual(
            (state["current"]["act"], state["current"]["chapter"]),
            ("第二幕", "左线"),
        )
        self.assertFalse(state["awaiting_branch"])
        await runtime.run_story_step()
        state = runtime.snapshot()["story_state"]
        self.assertTrue(state["finished"])
        self.assertEqual(state["path"], ["root", "left"])
        self.assertEqual(state["current_node"], "")

    async def test_round_advance_stops_at_round_boundary(self) -> None:
        """推进一轮只执行当前回合，下一回合留到下一次推进。"""
        runtime = self.runtime
        await runtime.save_scene(
            {
                "id": "two_rounds",
                "name": "两回合场景",
                "participants": ["lin"],
                "rounds": [
                    {
                        "label": "第一轮",
                        "beats": [
                            {
                                "verb": "tell",
                                "target": "lin",
                                "text": "先记录这一条。",
                            }
                        ],
                    },
                    {
                        "label": "第二轮",
                        "beats": [
                            {
                                "verb": "tell",
                                "target": "lin",
                                "text": "再记录这一条。",
                            }
                        ],
                    },
                ],
                "end_when": [],
                "reveals": [],
            }
        )
        await runtime.save_story_tree(
            {
                "root_id": "root",
                "nodes": [{"id": "root", "scene_id": "two_rounds"}],
                "edges": [],
            }
        )
        first = await runtime.advance_round()
        self.assertFalse(first["ended"])
        self.assertEqual(first["round"]["index"], 0)
        self.assertEqual(first["round"]["beats"], 1)
        state = runtime.snapshot()["story_state"]
        self.assertEqual(state["round_cursor"], 1)
        self.assertEqual(state["beat_cursor"], 0)
        self.assertFalse(state["finished"])
        second = await runtime.advance_round()
        self.assertTrue(second["ended"])
        self.assertEqual(second["end_reason"], "exhausted")
        self.assertTrue(runtime.snapshot()["story_state"]["finished"])

    async def test_live_feed_tracks_round_beats_and_outputs(self) -> None:
        """推进回合时 live 流按序记录节拍、台词与结束状态。"""
        runtime = self.runtime
        live = runtime.live_payload()
        for _ in range(5):
            if runtime.snapshot()["story_state"]["finished"]:
                break
            await runtime.advance_round()
            live = runtime.live_payload()
            if any(
                event["kind"] == "output" for event in live["events"]
            ):
                break
        kinds = [event["kind"] for event in live["events"]]
        self.assertGreater(live["seq"], 0)
        self.assertFalse(live["active"])
        self.assertEqual(kinds[-1], "idle")
        self.assertIn("started", kinds)
        self.assertIn("beat_started", kinds)
        self.assertIn("beat_finished", kinds)
        self.assertIn("round_finished", kinds)
        self.assertEqual(
            [event["seq"] for event in live["events"]],
            sorted(event["seq"] for event in live["events"]),
        )
        output = next(
            (event for event in live["events"] if event["kind"] == "output"),
            None,
        )
        self.assertIsNotNone(output)
        self.assertIn(output["role_id"], {"lin", "zhou"})
        self.assertTrue(output["text"])
        self.assertIn("scene_name", live["context"])

    async def test_scene_end_condition_stops_before_later_rounds(self) -> None:
        """自动条件在回合边界成立时提前结束，不再执行后续回合。"""
        runtime = self.runtime
        await runtime.save_fact(
            {
                "id": "secret",
                "text": "只有林夏后来才知道的秘密。",
                "reveal_to": ["lin"],
            }
        )
        await runtime.save_scene(
            {
                "id": "conditional",
                "name": "条件结束场景",
                "participants": ["lin"],
                "rounds": [
                    {
                        "label": "揭示",
                        "beats": [
                            {
                                "verb": "tell",
                                "target": "lin",
                                "text": "你知道了秘密。",
                                "reveals": ["secret"],
                            }
                        ],
                    },
                    {
                        "label": "不应执行",
                        "beats": [
                            {
                                "verb": "tell",
                                "target": "lin",
                                "text": "这一拍不应执行。",
                            }
                        ],
                    },
                ],
                "end_when": [
                    {"fact_id": "secret", "role_id": "lin"}
                ],
                "reveals": [],
            }
        )
        await runtime.save_story_tree(
            {
                "root_id": "root",
                "nodes": [{"id": "root", "scene_id": "conditional"}],
                "edges": [],
            }
        )
        result = await runtime.advance_round()
        self.assertTrue(result["ended"])
        self.assertEqual(result["end_reason"], "conditions")
        self.assertEqual(result["round"]["index"], 0)
        self.assertEqual(result["round"]["beats"], 1)
        state = runtime.snapshot()["story_state"]
        self.assertTrue(state["finished"])
        self.assertIn("lin", _holders(runtime, "secret"))

    async def test_scene_end_marker_ends_scene(self) -> None:
        """显式结束时刻在结算后结束场景，原因可观测。"""
        runtime = self.runtime
        await runtime.save_scene(
            {
                "id": "marked",
                "name": "显式结束场景",
                "participants": ["lin"],
                "rounds": [
                    {
                        "label": "最后一轮",
                        "beats": [
                            {
                                "verb": "tell",
                                "target": "lin",
                                "text": "最后一条记录。",
                            },
                            {"verb": "end", "note": "到此结束"},
                        ],
                    }
                ],
                "end_when": [],
                "reveals": [],
            }
        )
        await runtime.save_story_tree(
            {
                "root_id": "root",
                "nodes": [{"id": "root", "scene_id": "marked"}],
                "edges": [],
            }
        )
        result = await runtime.advance_round()
        self.assertTrue(result["ended"])
        self.assertEqual(result["end_reason"], "end_marker")
        self.assertEqual(result["round"]["beats"], 2)
        self.assertTrue(runtime.snapshot()["story_state"]["finished"])

    async def test_seek_node_and_run_state_recovery(self) -> None:
        """seek 截断路径；重启从 run-state 恢复节点与节拍。"""
        with tempfile.TemporaryDirectory() as directory:
            first = open_runtime(
                EXAMPLES / "story.json", save_dir=directory
            )
            await first.start()
            try:
                await first.run_story_step()
                state = await first.seek_node("story-3", round_cursor=1)
                self.assertEqual(
                    state["path"], ["story-1", "story-2", "story-3"]
                )
                self.assertEqual(state["current_node"], "story-3")
                self.assertEqual(state["round_cursor"], 1)
                self.assertEqual(state["beat_cursor"], 0)
                await first.reset_story()
                reset_snapshot = first.snapshot()
                self.assertEqual(
                    reset_snapshot["outputs_marker"],
                    reset_snapshot["outputs_total"],
                )
                state = await first.seek_node("story-2")
                self.assertEqual(state["path"], ["story-1", "story-2"])
            finally:
                await first.close()

            second = open_runtime(
                EXAMPLES / "story.json", save_dir=directory
            )
            try:
                state = second.snapshot()["story_state"]
                self.assertEqual(state["current_node"], "story-2")
                self.assertEqual(state["path"], ["story-1", "story-2"])
                self.assertEqual(state["round_cursor"], 0)
                self.assertEqual(state["beat_cursor"], 0)
            finally:
                await second.close()

    async def test_world_update_applies_to_live_adapter(self) -> None:
        """世界状态与角色已知视图保存后立即写入运行中的适配器。"""
        runtime = self.runtime
        await runtime.update_project(
            {
                "state": {"weather": "雨"},
                "role_views": {"lin": {"location": "灯塔"}},
            }
        )
        snapshot = runtime.snapshot()
        self.assertEqual(snapshot["project"]["state"]["weather"], "雨")
        self.assertEqual(snapshot["world"]["state"]["weather"], "雨")
        self.assertEqual(runtime._adapter.role_views["lin"]["location"], "灯塔")
        with self.assertRaisesRegex(ValueError, "未知角色"):
            await runtime.update_project(
                {"role_views": {"missing": {"location": "某处"}}}
            )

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
        with self.assertRaisesRegex(ValueError, "仍被引用"):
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

    async def test_channel_matrix_replaces_edges_and_syncs_session(self) -> None:
        """矩阵一次增删多条边，已有配置按提交内容保留。"""
        runtime = self.runtime
        await runtime.apply_channel_matrix(
            [
                {"source": "lin", "target": "zhou", "can_activate": False},
                {"source": "zhou", "target": "lin", "visible": False},
            ]
        )
        channels = {
            (item["source"], item["target"]): item
            for item in runtime.snapshot()["project"]["channels"]
        }
        self.assertEqual(set(channels), {("lin", "zhou"), ("zhou", "lin")})
        self.assertFalse(channels[("lin", "zhou")]["can_activate"])
        await runtime.apply_channel_matrix(
            [{"source": "lin", "target": "zhou", "can_activate": False}]
        )
        channels = runtime.snapshot()["project"]["channels"]
        self.assertEqual(
            [(item["source"], item["target"]) for item in channels],
            [("lin", "zhou")],
        )
        topology = runtime._session.inspect().topology
        self.assertEqual(
            {
                (item["source"], item["target"])
                for item in topology["edges"]
            },
            {("lin", "zhou")},
        )
        with self.assertRaisesRegex(ValueError, "自身"):
            await runtime.apply_channel_matrix(
                [{"source": "lin", "target": "lin"}]
            )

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

    async def test_stage_layout_saves_and_prunes_deleted_roles(self) -> None:
        """舞台保存背景与站位，删除角色时同步清理它的节点。"""
        runtime = self.runtime
        await runtime.save_stage(
            {
                "background": "#1a2b3c",
                "nodes": {
                    "lin": {"x": 18, "y": 40.5},
                    "zhou": {"x": 76, "y": 62},
                },
            }
        )
        stage = runtime.snapshot()["project"]["stage"]
        self.assertEqual(stage["background"], "#1a2b3c")
        self.assertEqual(
            {item["role_id"]: (item["x"], item["y"]) for item in stage["nodes"]},
            {"lin": (18.0, 40.5), "zhou": (76.0, 62.0)},
        )
        await runtime.create_role({"id": "stage_guest", "name": "路人"})
        await runtime.save_stage(
            {
                "nodes": {
                    "lin": {"x": 18, "y": 40.5},
                    "stage_guest": {"x": 50, "y": 20},
                }
            }
        )
        await runtime.delete_role("stage_guest")
        stage = runtime.snapshot()["project"]["stage"]
        self.assertEqual(
            [item["role_id"] for item in stage["nodes"]], ["lin"]
        )
        self.assertEqual(stage["background"], "#1a2b3c")
        with self.assertRaisesRegex(ValueError, "未知角色"):
            await runtime.save_stage(
                {"nodes": {"ghost": {"x": 10, "y": 10}}}
            )
        with self.assertRaisesRegex(ValueError, "0 到 100"):
            await runtime.save_stage(
                {"nodes": {"lin": {"x": -1, "y": 10}}}
            )
        with self.assertRaisesRegex(ValueError, "不支持的舞台字段"):
            await runtime.save_stage({"zoom": 2})

    async def test_event_records_world_event_history(self) -> None:
        """环境事件保持世界事件语义，而不是退化为普通消息。"""
        runtime = self.runtime
        await runtime.run_event("chapter1")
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

    async def test_environment_patch_applies_and_records_change(self) -> None:
        """环境事件按角色应用卡补丁，并把变更写回结果与记录。"""
        runtime = StudioRuntime(
            StudioProject.from_dict(make_template("game"))
        )
        await runtime.start()
        try:
            await runtime.save_event(
                {
                    "id": "alert",
                    "name": "警戒",
                    "kind": "alert",
                    "text": "警报响起。",
                    "activation": "never",
                    "audience": ["blacksmith"],
                    "reply_audience": ["elder"],
                    "max_depth": 0,
                    "patch": {
                        "blacksmith": {"data": {"mood": "alert"}}
                    },
                }
            )
            result = await runtime.run_event("alert")
            view = runtime._session.get_role_view("blacksmith")
            self.assertEqual(view.card.data["mood"], "alert")
            self.assertTrue(
                any(
                    change["field"] == "data" and change["accepted"]
                    for change in result["results"][0]["changes"]
                )
            )
        finally:
            await runtime.stop()

    async def test_scene_entry_reveals_facts_before_beats(self) -> None:
        """场景入口会先更新事实台账，再执行第一个节拍。"""
        runtime = self.runtime
        await runtime.save_scene(
            {
                "id": "reveal_scene",
                "name": "揭示场景",
                "participants": ["lin"],
                "rounds": [
                    {
                        "label": "",
                        "beats": [
                            {
                                "verb": "tell",
                                "target": "lin",
                                "text": "你看到了断线。",
                            }
                        ],
                    }
                ],
                "end_when": [],
                "reveals": ["cut_wire"],
            }
        )
        before = _holders(runtime, "cut_wire")
        self.assertNotIn("lin", before)
        await runtime.run_scene("reveal_scene")
        self.assertIn("lin", _holders(runtime, "cut_wire"))

    async def test_event_delete_is_idempotent_only_once(self) -> None:
        """事件删除立即生效，重复删除明确失败。"""
        runtime = self.runtime
        await runtime.save_event(
            {
                "id": "temporary",
                "name": "临时事件",
                "kind": "test",
                "text": "只用于删除测试。",
            }
        )
        await runtime.delete_event("temporary")
        self.assertNotIn("temporary", runtime.project.event_map())
        with self.assertRaisesRegex(ValueError, "事件不存在"):
            await runtime.delete_event("temporary")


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

    async def test_export_import_preserves_round_cursor_and_last_beat(self) -> None:
        """导出包含回合游标与最后一拍；导入后从原位置继续。"""
        with tempfile.TemporaryDirectory() as source_dir:
            with tempfile.TemporaryDirectory() as target_dir:
                source = open_runtime(
                    EXAMPLES / "story.json", save_dir=source_dir
                )
                await source.start()
                try:
                    await source.save_scene(
                        {
                            "id": "two_rounds",
                            "name": "两回合场景",
                            "participants": ["lin"],
                            "rounds": [
                                {
                                    "label": "第一回合",
                                    "beats": [
                                        {
                                            "verb": "ask",
                                            "target": "lin",
                                            "text": "第一拍",
                                        }
                                    ],
                                },
                                {
                                    "label": "第二回合",
                                    "beats": [
                                        {
                                            "verb": "ask",
                                            "target": "lin",
                                            "text": "第二拍",
                                        }
                                    ],
                                },
                            ],
                            "end_when": [],
                            "reveals": [],
                        }
                    )
                    await source.save_story_tree(
                        {
                            "root_id": "only",
                            "nodes": [
                                {"id": "only", "scene_id": "two_rounds"}
                            ],
                            "edges": [],
                        }
                    )
                    await source.run_story_step()
                    payload = await source.export_state()
                    await source.run_story_step()
                finally:
                    await source.close()

                self.assertEqual(payload["story"]["round_cursor"], 1)
                self.assertEqual(payload["story"]["beat_cursor"], 0)
                self.assertEqual(
                    payload["story"]["last_beat"],
                    {
                        "scene_id": "two_rounds",
                        "round_index": 0,
                        "beat_index": 0,
                    },
                )

                target = open_runtime(
                    EXAMPLES / "story.json", save_dir=target_dir
                )
                await target.start()
                try:
                    await target.import_state(payload)
                    state = target.snapshot()["story_state"]
                finally:
                    await target.close()

        self.assertFalse(state["finished"])
        self.assertEqual(state["current_node"], "only")
        self.assertEqual(state["round_cursor"], 1)
        self.assertEqual(state["beat_cursor"], 0)
        self.assertEqual(state["last_beat"], payload["story"]["last_beat"])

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
                and "灯塔不是被风吹灭的" in entry.payload.get("text", "")
                for entry in history or ()
            )
        )
        cut_wire = next(
            item for item in snapshot["facts"] if item["id"] == "cut_wire"
        )
        self.assertEqual(sorted(cut_wire["holders"]), ["lin", "zhou"])


class ObservationTests(unittest.IsolatedAsyncioTestCase):
    """Studio 通过 pipeline 只读合同读取活动、拓扑与最近上下文。"""

    async def test_inspection_and_context_cache(self) -> None:
        """运行一次后快照包含活动合同与 ContextBuilt；停止后缓存清空。"""
        runtime = open_runtime(EXAMPLES / "story.json")
        await runtime.start()
        try:
            before = runtime.snapshot()
            self.assertEqual(before["contexts"], {})
            self.assertTrue(before["inspection"]["roles"])
            await runtime.run_story_step()
            snapshot = runtime.snapshot()
            inspection = snapshot["inspection"]
            self.assertEqual(
                set(inspection),
                {"roles", "topology", "scheduler", "usage", "recovery"},
            )
            self.assertIn("lin", snapshot["contexts"])
            entry = snapshot["contexts"]["lin"]
            self.assertGreater(entry["message_count"], 0)
            self.assertIsInstance(entry["blocks"], list)
            direct = await runtime.inspect()
            self.assertEqual(
                [item["role_id"] for item in direct["roles"]],
                [item["role_id"] for item in inspection["roles"]],
            )
        finally:
            await runtime.stop()
        self.assertEqual(runtime.snapshot()["contexts"], {})


class StoryExampleTests(unittest.IsolatedAsyncioTestCase):
    """三个内置故事案例通过 Studio 高层动词完整回放。"""

    async def test_story_examples_run_end_to_end(self) -> None:
        """每个案例的故事线、输出与角色变化符合迁移后的设计。"""
        expected = {
            "greyhaven": (8, 7, 1),
            "whisper": (8, 6, 0),
            "council": (8, 5, 0),
        }
        for name, (steps, outputs, changes) in expected.items():
            runtime = open_runtime(EXAMPLES / f"{name}.json")
            await runtime.start()
            try:
                results = await _run_story(runtime)
                snapshot = runtime.snapshot()
            finally:
                await runtime.stop()
            self.assertEqual(len(results), steps, name)
            self.assertEqual(snapshot["outputs_total"], outputs, name)
            self.assertEqual(snapshot["changes_total"], changes, name)
            self.assertEqual(snapshot["submissions_total"], steps, name)
            for output in snapshot["outputs"]:
                self.assertTrue(output["turn_id"], name)
                self.assertIsInstance(output["step"], int)

    async def test_event_depth_limit_stops_cascade(self) -> None:
        """环境事件自带传播深度时只运行收件人，不沿角色边继续级联。"""
        runtime = open_runtime(EXAMPLES / "greyhaven.json")
        await runtime.start()
        try:
            await runtime.run_event("opening")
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
            results = await _run_story(runtime)
            oren = next(
                result["results"][0]
                for result in results
                if result["results"]
                and result["results"][0]["role_id"] == "oren"
            )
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
            await _run_story(runtime)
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
                names = [event["name"] for event in first.snapshot()["trace"]]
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
    """自动保存：编辑器修改立即写回项目文件，显式保存仍可兜底。"""

    async def test_edits_autosave_and_explicit_save_is_idempotent(self) -> None:
        """更新角色后文件立即变化；显式保存不改变结果。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "project.json"
            shutil.copy(EXAMPLES / "story.json", path)
            runtime = open_runtime(path)
            await runtime.start()
            try:
                self.assertFalse(runtime.snapshot()["project_dirty"])
                await runtime.update_role("lin", {"persona": "自动保存的人设"})
                self.assertFalse(runtime.snapshot()["project_dirty"])
                self.assertEqual(
                    load_project(path).role_map()["lin"].persona,
                    "自动保存的人设",
                )
                await runtime.save()
                self.assertFalse(runtime.snapshot()["project_dirty"])
                self.assertEqual(
                    load_project(path).role_map()["lin"].persona,
                    "自动保存的人设",
                )
            finally:
                await runtime.stop()

    async def test_examples_do_not_autosave_into_repository(self) -> None:
        """直接打开内置示例编辑时只保留脏标记，不写回 examples 文件。"""
        example = EXAMPLES / "story.json"
        before = load_project(example).role_map()["lin"].persona
        runtime = open_runtime(example)
        await runtime.start()
        try:
            await runtime.update_role("lin", {"persona": "仅内存的人设"})
            self.assertTrue(runtime.snapshot()["project_dirty"])
            self.assertEqual(
                load_project(example).role_map()["lin"].persona, before
            )
        finally:
            await runtime.stop()

    async def test_snapshot_reports_legacy_migration_backup(self) -> None:
        """旧项目自动迁移后快照给出备份路径，供顶栏提示。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "project.json"
            data = make_template("game")
            data.pop("story_tree")
            data["story"] = [{"kind": "scene", "ref": "market"}]
            path.write_text(
                json.dumps(data, ensure_ascii=False), encoding="utf-8"
            )
            runtime = open_runtime(path)
            try:
                migration = runtime.snapshot()["migration"]
                self.assertTrue(migration["migrated"])
                self.assertEqual(
                    Path(migration["backup_path"]),
                    path.with_name("project.json.bak"),
                )
                self.assertTrue(path.with_name("project.json.bak").is_file())
            finally:
                await runtime.stop()

    async def test_restart_keeps_project_as_card_authority(self):
        """自动保存后重启仍以项目文件为角色内容权威。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "project.json"
            shutil.copy(EXAMPLES / "story.json", path)
            first = open_runtime(path, save_dir=directory)
            await first.start()
            try:
                await first.update_role("lin", {"persona": "自动保存的人设"})
            finally:
                await first.close()

            second = open_runtime(path, save_dir=directory)
            await second.start()
            try:
                project_persona = second.project.role_map()["lin"].persona
                view = second._session.get_role_view("lin")
                self.assertEqual(view.card.persona, project_persona)
                self.assertEqual(project_persona, "自动保存的人设")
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
        self.assertEqual(snapshot["trace_total"], EVENT_WINDOW + 100)
        self.assertEqual(len(snapshot["trace"]), EVENT_WINDOW)
        self.assertEqual(
            snapshot["trace"][-1]["data"]["index"], EVENT_WINDOW + 99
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


async def _run_story(runtime: StudioRuntime) -> list[dict]:
    """推进整条故事线，返回每次步骤的捕获结果。"""
    results: list[dict] = []
    while not runtime.snapshot()["story_state"]["finished"]:
        results.append(await runtime.run_story_step())
    return results


def _holders(runtime: StudioRuntime, fact_id: str) -> list[str]:
    """从快照读取一条事实的持有者。"""
    return next(
        item["holders"]
        for item in runtime.snapshot()["facts"]
        if item["id"] == fact_id
    )


if __name__ == "__main__":
    unittest.main()
