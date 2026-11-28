"""Studio 项目合同与模板测试。"""

from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path

from conversation.runtime.activation import ActivationPolicy
from studio.project import StudioProject, load_project, save_project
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
            policy = ActivationPolicy.from_dict(config)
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

    def test_save_round_trip(self) -> None:
        """保存后重新加载应保持项目内容。"""
        project = load_project(EXAMPLES / "story.json")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "nested" / "project.json"
            save_project(project, path)
            restored = load_project(path)
        self.assertEqual(restored.to_dict(), project.to_dict())


if __name__ == "__main__":
    unittest.main()
