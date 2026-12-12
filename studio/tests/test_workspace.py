"""Studio 项目工作区测试。"""

from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path

from studio.project import load_project
from studio.templates import make_template
from studio.workspace import StudioWorkspace

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


class WorkspaceTests(unittest.TestCase):
    """项目创建、清单、解析与示例复制。"""

    def test_create_list_and_resolve(self) -> None:
        """新建项目会生成目录与 project.json，并出现在清单中。"""
        with tempfile.TemporaryDirectory() as directory:
            workspace = StudioWorkspace(directory)
            entry = workspace.create(
                "临街工作台",
                project_id="demo",
                template="blank",
            )
            self.assertEqual(entry.id, "demo")
            self.assertEqual(entry.name, "临街工作台")
            project = load_project(workspace.resolve("demo") / "project.json")
            self.assertEqual(project.name, "临街工作台")
            self.assertEqual(len(project.roles), 0)
            self.assertEqual(project.scenes, ())
            entries = workspace.list()
            self.assertEqual([item.id for item in entries], ["demo"])

    def test_duplicate_and_delete_project(self) -> None:
        """复制只带项目定义，删除会移除目录。"""
        with tempfile.TemporaryDirectory() as directory:
            workspace = StudioWorkspace(directory)
            workspace.create("Demo", project_id="demo", template="blank")
            (Path(directory) / "demo" / "records.sqlite3").write_text("x")
            entry = workspace.duplicate(
                "demo",
                name="Demo Copy",
                new_project_id="demo-copy",
            )
            self.assertEqual(entry.id, "demo-copy")
            self.assertEqual(entry.name, "Demo Copy")
            self.assertEqual(entry.role_count, 0)
            copied_dir = workspace.resolve("demo-copy")
            self.assertTrue((copied_dir / "project.json").is_file())
            self.assertFalse((copied_dir / "records.sqlite3").exists())
            workspace.delete("demo-copy")
            self.assertFalse(copied_dir.exists())
            self.assertEqual([item.id for item in workspace.list()], ["demo"])

    def test_copy_example_creates_editable_project(self) -> None:
        """内置示例可以复制成工作区项目，并保留事件/场景/故事线。"""
        with tempfile.TemporaryDirectory() as directory:
            workspace = StudioWorkspace(directory, examples_root=EXAMPLES)
            entry = workspace.copy_example(
                "greyhaven",
                name="灰石镇副本",
                project_id="greyhaven-copy",
            )
            self.assertEqual(entry.name, "灰石镇副本")
            project = load_project(
                workspace.resolve("greyhaven-copy") / "project.json"
            )
            self.assertEqual(project.name, "灰石镇副本")
            self.assertTrue(project.events)
            self.assertTrue(project.scenes)
            self.assertTrue(project.story_tree.nodes)

    def test_preview_id_resolves_final_directory(self) -> None:
        """目录预览返回实际会创建的名字，且不落盘。"""
        with tempfile.TemporaryDirectory() as directory:
            workspace = StudioWorkspace(directory)
            chinese = workspace.preview_id("测试空ID")["project_id"]
            self.assertRegex(chinese, re.compile(r"^project-\d{8}$"))
            first = workspace.preview_id("Demo")
            self.assertEqual(first["project_id"], "demo")
            self.assertTrue(first["available"])
            workspace.create("Demo", project_id="demo", template="blank")
            second = workspace.preview_id("Demo")
            self.assertEqual(second["project_id"], "demo-2")
            copied = workspace.preview_id(
                "中文副本", source_project_id="demo"
            )
            self.assertEqual(copied["project_id"], "demo-copy")
            explicit = workspace.preview_id("Other", project_id="demo")
            self.assertFalse(explicit["available"])
            self.assertIn("已存在", explicit["message"])
            unsafe = workspace.preview_id("Other", project_id="../escape")
            self.assertFalse(unsafe["available"])
            self.assertIn("非法项目 id", unsafe["message"])
            self.assertEqual(
                sorted(path.name for path in Path(directory).iterdir()),
                ["demo"],
            )

    def test_reject_duplicate_and_unsafe_ids(self) -> None:
        """重复目录与路径型 id 被拒绝。"""
        with tempfile.TemporaryDirectory() as directory:
            workspace = StudioWorkspace(directory)
            workspace.create("Demo", project_id="demo", template="blank")
            with self.assertRaisesRegex(ValueError, "已存在"):
                workspace.create("Again", project_id="demo", template="blank")
            with self.assertRaisesRegex(ValueError, "非法项目 id"):
                workspace.create("Bad", project_id="../escape", template="blank")
            with self.assertRaisesRegex(ValueError, "非法项目 id"):
                workspace.create("Bad", project_id="a:b", template="blank")

    def test_examples_are_read_only_entries(self) -> None:
        """示例清单只返回内置示例元数据，不在工作区创建目录。"""
        with tempfile.TemporaryDirectory() as directory:
            workspace = StudioWorkspace(directory, examples_root=EXAMPLES)
            examples = workspace.examples()
            self.assertTrue(any(item.id == "greyhaven" for item in examples))
            self.assertEqual(workspace.list(), [])
            self.assertFalse((Path(directory) / "greyhaven").exists())

    def test_list_auto_migrates_legacy_project(self) -> None:
        """扫描工作区时旧 story 项目会被备份并升级为故事树。"""
        with tempfile.TemporaryDirectory() as directory:
            workspace = StudioWorkspace(directory)
            target = Path(directory) / "legacy"
            target.mkdir()
            data = make_template("game")
            data.pop("story_tree")
            data["story"] = [{"kind": "scene", "ref": "market"}]
            (target / "project.json").write_text(
                json.dumps(data, ensure_ascii=False), encoding="utf-8"
            )
            entries = workspace.list()
            self.assertEqual([item.id for item in entries], ["legacy"])
            self.assertFalse(entries[0].error)
            self.assertTrue(entries[0].migrated)
            self.assertTrue((target / "project.json.bak").is_file())
            project = load_project(target / "project.json")
            self.assertEqual(project.story_tree.root_id, "story-1")


if __name__ == "__main__":
    unittest.main()
