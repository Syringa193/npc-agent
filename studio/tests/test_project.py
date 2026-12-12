"""Studio 项目合同与模板测试。"""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from studio.migrate import migrate_project_data
from studio.project import StudioProject, load_project, save_project
from studio.providers import build_usage_pricer
from studio.templates import make_template

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


class ProjectTests(unittest.TestCase):
    """验证项目加载、引用完整性与序列化。"""

    def test_load_examples(self) -> None:
        """两个内置示例都应通过完整校验。"""
        game = load_project(EXAMPLES / "village.json")
        story = load_project(EXAMPLES / "story.json")
        self.assertEqual(game.profile, "reactive")
        self.assertEqual(story.profile, "speech")
        self.assertEqual(len(story.facts), 1)
        self.assertEqual(
            story.story_tree.node_map()["story-1"].act, "第一幕"
        )

    def test_scripted_examples_tag_known_roles(self) -> None:
        """内置 scripted 示例的多角色台词都标注了已知角色。"""
        for path in sorted(EXAMPLES.glob("*.json")):
            project = load_project(path)
            if project.provider.kind != "scripted":
                continue
            aliases = {
                alias
                for role in project.roles
                for alias in (role.id, role.name or role.id)
            }
            for line in project.provider.responses:
                prefix = line.split("|", 1)[0].strip()
                if len(project.roles) > 1:
                    self.assertIn(
                        prefix,
                        aliases,
                        f"{path.name} 的脚本响应未标注已知角色: {line}",
                    )
                elif "|" in line:
                    self.assertIn(
                        prefix,
                        aliases,
                        f"{path.name} 的脚本响应标注了未知角色: {line}",
                    )

    def test_story_node_act_chapter_round_trip(self) -> None:
        """故事节点的幕/章标签可保存、读取，并拒绝非字符串。"""
        data = make_template("game")
        nodes = data["story_tree"]["nodes"]
        nodes[0]["act"] = "第一幕"
        nodes[0]["chapter"] = "序章"
        nodes[1]["act"] = "第二幕"
        nodes[1]["chapter"] = "余波"
        project = StudioProject.from_dict(data)
        first = project.story_tree.node_map()[nodes[0]["id"]]
        self.assertEqual((first.act, first.chapter), ("第一幕", "序章"))
        payload = project.to_dict()
        self.assertEqual(
            payload["story_tree"]["nodes"][0]["act"], "第一幕"
        )
        self.assertEqual(
            payload["story_tree"]["nodes"][1]["chapter"], "余波"
        )
        bad = copy.deepcopy(data)
        bad["story_tree"]["nodes"][0]["act"] = 1
        with self.assertRaisesRegex(ValueError, "node.act"):
            StudioProject.from_dict(bad)

    def test_story_tree_validation(self) -> None:
        """严格树校验覆盖根、重复、引用、父节点、环、可达与分支命名。"""
        valid = make_template("game")
        StudioProject.from_dict(valid)

        cases = [
            (
                lambda data: data["story_tree"].update(root_id="missing"),
                "根节点不存在",
            ),
            (
                lambda data: data["story_tree"]["nodes"].append(
                    copy.deepcopy(data["story_tree"]["nodes"][0])
                ),
                "重复的故事节点 id",
            ),
            (
                lambda data: data["story_tree"]["nodes"][1].update(
                    scene_id="missing"
                ),
                "未知场景",
            ),
            (
                lambda data: data["story_tree"]["edges"][0].update(
                    target="ghost"
                ),
                "终点不存在",
            ),
            (
                lambda data: data["story_tree"]["edges"].append(
                    {
                        "id": "edge-back",
                        "source": "story-2",
                        "target": "story-1",
                        "label": "回到根",
                    }
                ),
                "根节点不能有入边",
            ),
            (
                lambda data: data["story_tree"]["nodes"].append(
                    {"id": "story-3", "scene_id": "market"}
                )
                or data["story_tree"]["edges"].extend(
                    [
                        {
                            "id": "edge-1b",
                            "source": "story-1",
                            "target": "story-3",
                            "label": "继续",
                        },
                        {
                            "id": "edge-2b",
                            "source": "story-2",
                            "target": "story-3",
                            "label": "继续",
                        },
                    ]
                ),
                "多个父节点",
            ),
            (
                lambda data: data["story_tree"]["nodes"].append(
                    {"id": "lost", "scene_id": "market"}
                ),
                "不可达",
            ),
            (
                lambda data: data["story_tree"]["nodes"].extend(
                    [
                        {"id": "cycle-a", "scene_id": "market"},
                        {"id": "cycle-b", "scene_id": "market"},
                    ]
                )
                or data["story_tree"]["edges"].extend(
                    [
                        {
                            "id": "cycle-1",
                            "source": "cycle-a",
                            "target": "cycle-b",
                            "label": "继续",
                        },
                        {
                            "id": "cycle-2",
                            "source": "cycle-b",
                            "target": "cycle-a",
                            "label": "继续",
                        },
                    ]
                ),
                "存在环",
            ),
            (
                lambda data: data["story_tree"]["nodes"].append(
                    {"id": "story-3", "scene_id": "market"}
                )
                or data["story_tree"]["edges"][0].update(label="同名")
                or data["story_tree"]["edges"].append(
                    {
                        "id": "edge-b",
                        "source": "story-1",
                        "target": "story-3",
                        "label": "同名",
                    }
                ),
                "分支 label 重复",
            ),
            (
                lambda data: data["story_tree"]["edges"][0].update(label=""),
                "需要 label",
            ),
        ]
        for mutate, message in cases:
            data = copy.deepcopy(valid)
            mutate(data)
            if len(data["story_tree"]["nodes"]) > 1 and any(
                edge["label"] == "" for edge in data["story_tree"]["edges"]
            ):
                # 单出边允许空 label；该用例仍需构造多出边才能触发校验。
                data["story_tree"]["nodes"].append(
                    {"id": "story-3", "scene_id": "market"}
                )
                data["story_tree"]["edges"].append(
                    {
                        "id": "edge-empty",
                        "source": "story-1",
                        "target": "story-3",
                        "label": "",
                    }
                )
            with self.assertRaisesRegex(ValueError, message):
                StudioProject.from_dict(data)

    def test_legacy_story_is_rejected_and_migratable(self) -> None:
        """旧 story 字段给出明确错误，并可由一次性迁移转换。"""
        data = make_template("narrative")
        tree = data.pop("story_tree")
        scene_ids = {node["scene_id"] for node in tree["nodes"]}
        data["scenes"] = [
            scene for scene in data["scenes"] if scene["id"] not in scene_ids
        ]
        data["scenes"].append(
            {
                "id": "letters",
                "name": "旧车站的对话",
                "participants": ["lin", "zhou"],
                "rounds": [
                    {
                        "label": "",
                        "beats": [
                            {
                                "verb": "ask",
                                "target": "lin",
                                "text": "这封信是谁寄来的？",
                            }
                        ],
                    }
                ],
                "end_when": [],
                "reveals": [],
            }
        )
        data["story"] = [
            {"kind": "event", "ref": "chapter1"},
            {"kind": "event", "ref": "chapter2"},
            {"kind": "scene", "ref": "letters"},
        ]
        with self.assertRaisesRegex(ValueError, "story_tree"):
            StudioProject.from_dict(data)

        migrated = StudioProject.from_dict(migrate_project_data(data))
        self.assertEqual(len(migrated.story_tree.nodes), 3)
        self.assertEqual(
            migrated.story_tree.nodes[0].scene_id, "chapter1_beat"
        )
        self.assertEqual(migrated.story_tree.root_id, "story-1")
        self.assertEqual(
            [edge.target for edge in migrated.story_tree.edges],
            ["story-2", "story-3"],
        )

        with self.assertRaisesRegex(ValueError, "同时包含"):
            migrate_project_data({**copy.deepcopy(data), "story_tree": {}})
        without_story = copy.deepcopy(data)
        without_story.pop("story")
        with self.assertRaisesRegex(ValueError, "既没有"):
            migrate_project_data(without_story)

    def test_reject_duplicate_role(self) -> None:
        """重复角色 id 应给出明确错误。"""
        data = make_template("game")
        data["roles"].append(copy.deepcopy(data["roles"][0]))
        with self.assertRaisesRegex(ValueError, "重复的 role id"):
            StudioProject.from_dict(data)

    def test_reject_unknown_channel_role(self) -> None:
        """通道不能引用不存在的角色。"""
        data = make_template("game")
        data["channels"][0]["target"] = "missing"
        with self.assertRaisesRegex(ValueError, "未知角色"):
            StudioProject.from_dict(data)

    def test_reject_duplicate_channel(self) -> None:
        """同一 source/target 只能声明一条通道，避免编辑与删除歧义。"""
        data = make_template("game")
        data["channels"].append(copy.deepcopy(data["channels"][0]))
        with self.assertRaisesRegex(ValueError, "重复的通道"):
            StudioProject.from_dict(data)

    def test_reject_self_channel(self) -> None:
        """通道不能把角色连接到自身。"""
        data = make_template("game")
        data["channels"].append(
            {"source": "blacksmith", "target": "blacksmith"}
        )
        with self.assertRaisesRegex(ValueError, "自身"):
            StudioProject.from_dict(data)

    def test_reject_empty_scripted_provider(self) -> None:
        """脚本 provider 必须提供至少一条响应。"""
        data = make_template("narrative")
        data["provider"]["responses"] = []
        with self.assertRaisesRegex(ValueError, "至少需要一条"):
            StudioProject.from_dict(data)

    def test_reject_invalid_beat_presentation_early(self) -> None:
        """场景节拍的呈现方式与来源在加载期校验，避免回放中途失败。"""
        data = make_template("game")
        data["scenes"][0]["rounds"][0]["beats"][0]["message_role"] = "tool"
        with self.assertRaisesRegex(ValueError, "message_role"):
            StudioProject.from_dict(data)
        data = make_template("game")
        data["scenes"][0]["rounds"][0]["beats"][0]["source_id"] = ""
        with self.assertRaisesRegex(ValueError, "source_id"):
            StudioProject.from_dict(data)
        data = make_template("game")
        data["events"][0]["activation"] = "sometimes"
        with self.assertRaisesRegex(ValueError, "activation"):
            StudioProject.from_dict(data)

    def test_openai_provider_without_model_leaves_env_routing(self) -> None:
        """未显式配置模型时不写入占位模型名，真实模型由环境变量提供。"""
        data = make_template("game")
        data["provider"] = {"kind": "openai"}
        project = StudioProject.from_dict(data)
        self.assertEqual(project.provider.model, "")

    def test_event_controls_parse_and_round_trip(self) -> None:
        """环境事件支持收件人、回应受众与传播控制，并可无损还原。"""
        data = make_template("game")
        data["events"][0].update(
            {
                "source_id": "world",
                "activation": "force",
                "audience": ["blacksmith"],
                "reply_audience": ["elder"],
                "whisper": True,
                "max_depth": 0,
                "speech_activation": "never",
                "interrupt": True,
            }
        )
        project = StudioProject.from_dict(data)
        event = project.events[0]
        self.assertEqual(event.audience, ("blacksmith",))
        self.assertEqual(event.reply_audience, ("elder",))
        self.assertTrue(event.whisper)
        self.assertEqual(event.max_depth, 0)
        self.assertTrue(event.interrupt)
        restored = StudioProject.from_dict(project.to_dict())
        self.assertEqual(restored.to_dict(), project.to_dict())

    def test_default_propagation_is_single_round(self) -> None:
        """未显式配置传播时，事件与节拍默认不外传且听众只听。"""
        data = make_template("blank")
        data["roles"] = [{"id": "hero", "name": "主角"}]
        data["events"] = [{"id": "noise", "name": "响动", "text": "远处传来响动。"}]
        data["scenes"] = [
            {
                "id": "scene",
                "name": "场景",
                "rounds": [
                    {
                        "label": "",
                        "beats": [
                            {
                                "verb": "receive",
                                "target": "hero",
                                "text": "你听见了吗？",
                            },
                            {
                                "verb": "tell",
                                "target": "hero",
                                "text": "只记录这条事实。",
                            },
                        ],
                    }
                ],
                "end_when": [],
            }
        ]
        data["story_tree"] = {
            "root_id": "node",
            "nodes": [{"id": "node", "scene_id": "scene"}],
            "edges": [],
        }
        project = StudioProject.from_dict(data)
        event = project.events[0]
        self.assertEqual(event.max_depth, 0)
        self.assertEqual(event.speech_activation.value, "never")
        receive, tell = project.scenes[0].rounds[0].beats
        self.assertEqual(receive.max_depth, 0)
        self.assertEqual(receive.speech_activation.value, "never")
        self.assertIsNone(tell.max_depth)

    def test_load_project_auto_migrates_legacy_story(self) -> None:
        """加载旧 story 项目时自动备份并写回 story_tree。"""
        data = make_template("game")
        data.pop("story_tree")
        data["story"] = [{"kind": "scene", "ref": "market"}]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "project.json"
            path.write_text(
                json.dumps(data, ensure_ascii=False), encoding="utf-8"
            )
            project = load_project(path)
            self.assertEqual(project.story_tree.root_id, "story-1")
            self.assertEqual(
                project.story_tree.nodes[0].scene_id, "market"
            )
            self.assertTrue(
                path.with_name(path.name + ".bak").is_file()
            )
            migrated = json.loads(path.read_text(encoding="utf-8"))
            self.assertNotIn("story", migrated)
            self.assertIn("story_tree", migrated)

    def test_event_controls_are_validated(self) -> None:
        """环境传播控制的非法组合在加载期拒绝。"""
        cases = (
            ({"whisper": True}, "whisper 需要"),
            ({"whisper": True, "reply_audience": []}, "whisper 需要"),
            (
                {"interrupt": True},
                "interrupt 仅允许与 activation=force 搭配",
            ),
            ({"max_depth": -1}, "max_depth 必须是非负整数"),
            ({"audience": ["missing"]}, "未知角色"),
            ({"reply_audience": ["missing"]}, "未知角色"),
            ({"patch": {"missing": {"data": {}}}}, "未知角色"),
        )
        for patch, message in cases:
            data = make_template("game")
            data["events"][0].update(patch)
            with self.assertRaisesRegex(ValueError, message):
                StudioProject.from_dict(data)

    def test_scene_beats_parse_and_round_trip(self) -> None:
        """场景节拍支持对话动词、环境事件与控制字段，并可无损保存。"""
        data = make_template("game")
        data["scenes"][0]["rounds"] = [
            {
                "label": "对峙",
                "beats": [
                    {
                        "verb": "say",
                        "speaker": "blacksmith",
                        "targets": ["elder"],
                        "text": "钟声不是风。",
                        "whisper": True,
                        "activation": "force",
                        "max_depth": 1,
                        "speech_activation": "never",
                    },
                    {
                        "verb": "speak",
                        "target": "elder",
                        "note": "回应铁匠",
                        "audience": ["blacksmith"],
                        "max_depth": 1,
                        "speech_activation": "force",
                    },
                    {
                        "verb": "tell",
                        "target": "elder",
                        "text": "记录一条事实",
                        "source_id": "world",
                    },
                    {
                        "verb": "announce",
                        "target": "all",
                        "text": "广播",
                        "activation": "auto",
                        "audience": ["blacksmith"],
                        "whisper": True,
                        "max_depth": 0,
                    },
                    {
                        "verb": "environment",
                        "event_id": "bell",
                        "note": "插入环境节拍",
                    },
                ],
            }
        ]
        data["scenes"][0]["end_when"] = []
        project = StudioProject.from_dict(data)
        beats = project.scenes[0].rounds[0].beats
        say_step = beats[0]
        self.assertEqual(say_step.verb, "say")
        self.assertEqual(say_step.targets, ("elder",))
        self.assertTrue(say_step.whisper)
        self.assertEqual(say_step.activation.value, "force")
        speak_step = beats[1]
        self.assertEqual(speak_step.note, "回应铁匠")
        self.assertEqual(speak_step.audience, ("blacksmith",))
        environment = beats[4]
        self.assertEqual(environment.verb, "environment")
        self.assertEqual(environment.event_id, "bell")
        restored = StudioProject.from_dict(project.to_dict())
        self.assertEqual(restored.to_dict(), project.to_dict())

    def test_scene_end_marker_must_be_last(self) -> None:
        """结束时刻只能是最后一个回合的最后一个节拍。"""
        data = make_template("game")
        data["scenes"][0]["rounds"] = [
            {
                "label": "",
                "beats": [
                    {"verb": "end", "note": "提前结束"},
                    {
                        "verb": "announce",
                        "target": "all",
                        "text": "不可达",
                    },
                ],
            }
        ]
        with self.assertRaisesRegex(ValueError, "最后一个节拍"):
            StudioProject.from_dict(data)

        data = make_template("game")
        data["scenes"][0]["rounds"] = [
            {"label": "", "beats": [{"verb": "end", "note": ""}]},
            {"label": "", "beats": [{"verb": "end", "note": ""}]},
        ]
        with self.assertRaisesRegex(ValueError, "只能有一个"):
            StudioProject.from_dict(data)

        data = make_template("game")
        data["scenes"][0]["rounds"] = [
            {
                "label": "",
                "beats": [
                    {
                        "verb": "announce",
                        "target": "all",
                        "text": "正常结束",
                    },
                    {"verb": "end", "note": "到此结束"},
                ],
            }
        ]
        project = StudioProject.from_dict(data)
        self.assertEqual(
            project.scenes[0].rounds[0].beats[-1].verb, "end"
        )
        self.assertEqual(
            StudioProject.from_dict(project.to_dict()).to_dict(),
            project.to_dict(),
        )

    def test_scene_end_conditions_validate_references(self) -> None:
        """自动结束条件只引用已知事实和角色。"""
        data = make_template("game")
        data["scenes"][0]["end_when"] = [
            {"fact_id": "missing", "role_id": ""}
        ]
        with self.assertRaisesRegex(ValueError, "未知事实"):
            StudioProject.from_dict(data)
        data = make_template("game")
        data["scenes"][0]["end_when"] = [
            {"fact_id": "broken_axle", "role_id": "missing"}
        ]
        with self.assertRaisesRegex(ValueError, "未知角色"):
            StudioProject.from_dict(data)
        data = make_template("game")
        data["scenes"][0]["end_when"] = [
            {"fact_id": "broken_axle", "role_id": ""},
            {"fact_id": "broken_axle", "role_id": ""},
        ]
        with self.assertRaisesRegex(ValueError, "重复条件"):
            StudioProject.from_dict(data)

    def test_beats_migrate_to_single_beat_rounds(self) -> None:
        """旧平铺节拍按每拍一回合迁移，并补齐结束条件字段。"""
        data = make_template("game")
        scene = data["scenes"][0]
        beats = scene.pop("rounds")[0]["beats"]
        scene.pop("end_when")
        scene["beats"] = beats
        migrated = migrate_project_data(data)
        rounds = migrated["scenes"][0]["rounds"]
        self.assertEqual(len(rounds), len(beats))
        self.assertTrue(all(len(round["beats"]) == 1 for round in rounds))
        self.assertNotIn("beats", migrated["scenes"][0])
        self.assertEqual(migrated["scenes"][0]["end_when"], [])
        project = StudioProject.from_dict(migrated)
        self.assertEqual(
            [round.beats[0].verb for round in project.scenes[0].rounds],
            [beat["verb"] for beat in beats],
        )

    def test_load_project_auto_migrates_flat_beats(self) -> None:
        """加载旧节拍项目时自动备份并写回 rounds。"""
        data = make_template("game")
        scene = data["scenes"][0]
        beats = scene.pop("rounds")[0]["beats"]
        scene.pop("end_when")
        scene["beats"] = beats
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "project.json"
            path.write_text(
                json.dumps(data, ensure_ascii=False), encoding="utf-8"
            )
            project = load_project(path)
            self.assertTrue(project.scenes[0].rounds)
            self.assertTrue(
                path.with_name(path.name + ".bak").is_file()
            )
            migrated = json.loads(path.read_text(encoding="utf-8"))
            self.assertNotIn("beats", migrated["scenes"][0])
            self.assertIn("rounds", migrated["scenes"][0])

    def test_beats_reject_verb_parameter_mismatches(self) -> None:
        """动词语义不支持的参数在加载期拒绝，而不是回放中途失败。"""
        cases = (
            (
                {"target": "blacksmith", "text": "x"},
                "script.verb 不能为空",
            ),
            (
                {"verb": "say", "speaker": "blacksmith", "targets": ["elder"], "text": "x", "audience": ["elder"]},
                "say 不支持 audience",
            ),
            (
                {"verb": "ask", "target": "blacksmith", "text": "x", "activation": "never"},
                "固定使用 activation",
            ),
            (
                {"verb": "tell", "target": "blacksmith", "text": "x", "max_depth": 0},
                "tell 不支持",
            ),
            (
                {"verb": "receive", "target": "blacksmith", "text": "x", "whisper": True},
                "whisper 需要",
            ),
            (
                {"verb": "environment", "event_id": "bell", "text": "x"},
                "environment 节拍只支持",
            ),
            (
                {"verb": "environment"},
                "environment 节拍需要 event_id",
            ),
            (
                {"verb": "environment", "event_id": "missing"},
                "引用了未知事件",
            ),
        )
        for step, message in cases:
            data = make_template("game")
            data["scenes"][0]["rounds"] = [
                {"label": "", "beats": [step]}
            ]
            with self.assertRaisesRegex(ValueError, message):
                StudioProject.from_dict(data)

    def test_speech_profile_rejects_say_beats(self) -> None:
        """未安装传播组件的模板不能声明剧本台词。"""
        data = make_template("game")
        data["profile"] = "speech"
        data["scenes"][0]["rounds"] = [
            {
                "label": "",
                "beats": [
                    {
                        "verb": "say",
                        "speaker": "blacksmith",
                        "targets": ["elder"],
                        "text": "钟声不是风。",
                    }
                ],
            }
        ]
        with self.assertRaisesRegex(ValueError, "不能使用 say"):
            StudioProject.from_dict(data)

    def test_save_round_trip(self) -> None:
        """保存后重新加载应保持项目内容。"""
        project = load_project(EXAMPLES / "story.json")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "nested" / "project.json"
            save_project(project, path)
            restored = load_project(path)
        self.assertEqual(restored.to_dict(), project.to_dict())

    def test_stage_layout_is_validated_and_serialized(self) -> None:
        """舞台背景与角色站位可往返保存，非法颜色/角色/坐标被拒绝。"""
        data = make_template("game")
        roles = [item["id"] for item in data["roles"]]
        data["stage"] = {
            "background": "#123abc",
            "nodes": [
                {"role_id": roles[0], "x": 12.5, "y": 80},
                {"role_id": roles[1], "x": 70, "y": 30.5},
            ],
        }
        project = StudioProject.from_dict(data)
        self.assertEqual(project.stage.background, "#123abc")
        self.assertEqual(project.stage.node_map()[roles[0]].x, 12.5)
        self.assertEqual(
            project.to_dict()["stage"]["nodes"][1],
            {"role_id": roles[1], "x": 70.0, "y": 30.5},
        )

        cases = [
            (
                lambda item: item["stage"].update(background="navy"),
                "stage.background",
            ),
            (
                lambda item: item["stage"].update(
                    nodes=[{"role_id": "ghost", "x": 10, "y": 10}]
                ),
                "未知角色",
            ),
            (
                lambda item: item["stage"].update(
                    nodes=[
                        {"role_id": roles[0], "x": 10, "y": 10},
                        {"role_id": roles[0], "x": 20, "y": 20},
                    ]
                ),
                "重复的角色",
            ),
            (
                lambda item: item["stage"].update(
                    nodes=[{"role_id": roles[0], "x": 101, "y": 10}]
                ),
                "0 到 100",
            ),
            (
                lambda item: item["stage"].update(
                    nodes=[{"role_id": roles[0], "x": True, "y": 10}]
                ),
                "stage.nodes",
            ),
        ]
        for mutate, message in cases:
            with self.subTest(message=message):
                bad = copy.deepcopy(data)
                mutate(bad)
                with self.assertRaisesRegex(ValueError, message):
                    StudioProject.from_dict(bad)

    def test_provider_capabilities_are_parsed_and_serialized(self) -> None:
        """能力标签与上下文窗口可保存，非法值在加载时拒绝。"""
        data = make_template("game")
        data["provider"]["modalities"] = ["text", "tool_use"]
        data["provider"]["context_window"] = 8192
        project = StudioProject.from_dict(data)
        self.assertEqual(project.provider.modalities, ("text", "tool_use"))
        self.assertEqual(project.provider.context_window, 8192)
        self.assertEqual(
            project.to_dict()["provider"]["context_window"], 8192
        )

        bad = copy.deepcopy(data)
        bad["provider"]["modalities"] = ["vision"]
        with self.assertRaisesRegex(ValueError, "未知能力"):
            StudioProject.from_dict(bad)

        bad_window = copy.deepcopy(data)
        bad_window["provider"]["context_window"] = 0
        with self.assertRaisesRegex(ValueError, "正整数"):
            StudioProject.from_dict(bad_window)

    def test_provider_pricing_is_validated_and_calculated(self) -> None:
        """价格表按百万 token 计费，并拒绝未知字段或负数。"""
        data = make_template("game")
        data["provider"]["pricing"] = {
            "default": {
                "input_per_million": 1.0,
                "output_per_million": 2.0,
                "cache_read_per_million": 0.5,
            }
        }
        project = StudioProject.from_dict(data)
        price = build_usage_pricer(project.provider.pricing)
        self.assertIsNotNone(price)
        cost = price(
            "unknown-model",
            {
                "prompt_tokens": 1000,
                "completion_tokens": 500,
                "cache_read_tokens": 200,
            },
        )
        self.assertAlmostEqual(cost, 0.0019)

        bad = copy.deepcopy(data)
        bad["provider"]["pricing"]["default"]["mystery"] = 1
        with self.assertRaisesRegex(ValueError, "未知字段"):
            StudioProject.from_dict(bad)

        negative = copy.deepcopy(data)
        negative["provider"]["pricing"]["default"][
            "input_per_million"
        ] = -1
        with self.assertRaisesRegex(ValueError, "非负数"):
            StudioProject.from_dict(negative)


if __name__ == "__main__":
    unittest.main()
