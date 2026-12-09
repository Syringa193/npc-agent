"""Studio 项目合同与模板测试。"""

from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path

from conversation.activation import ActivationSettings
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

    def test_template_activation_config_matches_policy(self) -> None:
        """模板激活配置使用策略实际读取的 threshold 键。"""
        data = make_template("game")
        for role in data["roles"]:
            config = role["plugin_config"]["activation"]
            policy = ActivationSettings.from_dict(config)
            self.assertEqual(policy.threshold, config["threshold"])
            self.assertNotIn("salience_threshold", config)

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

    def test_reject_invalid_script_presentation_early(self) -> None:
        """脚本中的呈现方式与来源在加载期校验，避免回放中途失败。"""
        data = make_template("game")
        data["script"][0]["message_role"] = "tool"
        with self.assertRaisesRegex(ValueError, "message_role"):
            StudioProject.from_dict(data)
        data = make_template("game")
        data["script"][0]["source_id"] = ""
        with self.assertRaisesRegex(ValueError, "source_id"):
            StudioProject.from_dict(data)
        data = make_template("game")
        data["scenes"][0]["event"]["activation"] = "sometimes"
        with self.assertRaisesRegex(ValueError, "activation"):
            StudioProject.from_dict(data)

    def test_openai_provider_without_model_leaves_env_routing(self) -> None:
        """未显式配置模型时不写入占位模型名，真实模型由环境变量提供。"""
        data = make_template("game")
        data["provider"] = {"kind": "openai"}
        project = StudioProject.from_dict(data)
        self.assertEqual(project.provider.model, "")

    def test_scene_event_controls_parse_and_round_trip(self) -> None:
        """场景事件支持传播控制，并在保存后无损还原。"""
        data = make_template("game")
        data["scenes"][0]["event"].update(
            {
                "source_id": "world",
                "activation": "force",
                "audience": ["blacksmith"],
                "whisper": True,
                "max_depth": 0,
                "speech_activation": "never",
                "interrupt": True,
            }
        )
        project = StudioProject.from_dict(data)
        event = project.scenes[0].event
        self.assertEqual(event["audience"], ["blacksmith"])
        self.assertTrue(event["whisper"])
        self.assertEqual(event["max_depth"], 0)
        restored = StudioProject.from_dict(project.to_dict())
        self.assertEqual(restored.to_dict(), project.to_dict())

    def test_scene_event_controls_are_validated(self) -> None:
        """场景传播控制的非法组合在加载期拒绝。"""
        cases = (
            ({"whisper": True}, "whisper 需要"),
            ({"whisper": True, "audience": []}, "whisper 需要"),
            (
                {"interrupt": True},
                "interrupt 仅允许与 activation=force 搭配",
            ),
            ({"max_depth": -1}, "max_depth 必须是非负整数"),
            ({"audience": ["missing"]}, "未知角色"),
        )
        for patch, message in cases:
            data = make_template("game")
            data["scenes"][0]["event"].update(patch)
            with self.assertRaisesRegex(ValueError, message):
                StudioProject.from_dict(data)

    def test_script_verbs_parse_and_round_trip(self) -> None:
        """剧情步骤支持全部高层动词与控制字段，并可无损保存。"""
        data = make_template("game")
        data["script"] = [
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
        ]
        project = StudioProject.from_dict(data)
        say_step = project.script[0]
        self.assertEqual(say_step.verb, "say")
        self.assertEqual(say_step.targets, ("elder",))
        self.assertTrue(say_step.whisper)
        self.assertEqual(say_step.activation.value, "force")
        speak_step = project.script[1]
        self.assertEqual(speak_step.note, "回应铁匠")
        self.assertEqual(speak_step.audience, ("blacksmith",))
        restored = StudioProject.from_dict(project.to_dict())
        self.assertEqual(restored.to_dict(), project.to_dict())

    def test_script_rejects_verb_parameter_mismatches(self) -> None:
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
        )
        for step, message in cases:
            data = make_template("game")
            data["script"] = [step]
            with self.assertRaisesRegex(ValueError, message):
                StudioProject.from_dict(data)

    def test_speech_profile_rejects_say_scripts(self) -> None:
        """未安装传播组件的模板不能声明剧本台词。"""
        data = make_template("game")
        data["profile"] = "speech"
        data["script"] = [
            {
                "verb": "say",
                "speaker": "blacksmith",
                "targets": ["elder"],
                "text": "钟声不是风。",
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
