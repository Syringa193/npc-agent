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
