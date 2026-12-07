"""外置 Skills 插件测试：目录边界、按需正文、工具白名单与模板展开。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from conversation.role.agent.tools import ToolRegistry
from conversation.role.context.builder import ContextBuilder
from conversation.role.store.record_store import MemoryRecordStore
from conversation.role.types import (
    LLMRequest,
    LLMResponse,
    RoleCard,
    ToolCall,
    ToolResult,
    TrustLevel,
)
from conversation.types import Activation
from examples.skills import (
    READ_SKILL_TOOL,
    SkillBodyContributor,
    SkillCatalog,
    SkillIndexContributor,
    SkillPlugin,
    SkillRuntime,
    TemplateCatalog,
    expand_template,
    parse_frontmatter,
)
from pipeline import Pipeline
from tests.support.text_game import TextGame


def _write_skill(
    root: Path,
    name: str,
    description: str,
    body: str,
    *,
    allowed_tools: tuple[str, ...] | None = None,
    disabled: bool = False,
) -> Path:
    """在根目录下写入一个最小 SKILL.md 并返回路径。"""
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    lines = ["---", f"name: {name}", f"description: {description}"]
    if allowed_tools is not None:
        lines.append(
            "allowed-tools: [" + ", ".join(allowed_tools) + "]"
        )
    if disabled:
        lines.append("disable-model-invocation: true")
    lines.extend(["---", "", body, ""])
    path = directory / "SKILL.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


class SkillCatalogTest(unittest.TestCase):
    """目录发现、frontmatter 与路径边界。"""

    def test_catalog_reads_metadata_and_body(self):
        """元数据与正文分离读取。"""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _write_skill(
                root,
                "negotiation",
                "用于谈判",
                "先让对方说出底线。",
                allowed_tools=(READ_SKILL_TOOL, "recall"),
            )
            catalog = SkillCatalog([root])
            self.assertEqual(catalog.names(), ("negotiation",))
            meta = catalog.get("negotiation")
            self.assertIsNotNone(meta)
            assert meta is not None
            self.assertEqual(meta.description, "用于谈判")
            self.assertEqual(meta.allowed_tools, (READ_SKILL_TOOL, "recall"))
            self.assertEqual(catalog.body("negotiation"), "先让对方说出底线。")

    def test_frontmatter_supports_block_list_and_quotes(self):
        """缩进列表与引号可被最小 frontmatter 解析。"""
        metadata, body = parse_frontmatter(
            "---\n"
            "name: demo\n"
            'description: "带引号"\n'
            "allowed-tools:\n"
            "  - read_skill\n"
            "  - recall\n"
            "---\n"
            "正文\n"
        )
        self.assertEqual(metadata["description"], "带引号")
        self.assertEqual(metadata["allowed-tools"], ["read_skill", "recall"])
        self.assertEqual(body, "正文\n")

    def test_catalog_rejects_missing_description_and_bad_name(self):
        """缺少 description 或名字不合法的技能不会进入目录。"""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "missing").mkdir()
            (root / "missing" / "SKILL.md").write_text(
                "---\nname: missing\n---\n正文\n", encoding="utf-8"
            )
            (root / "bad").mkdir()
            (root / "bad" / "SKILL.md").write_text(
                "---\nname: Bad_Name\ndescription: x\n---\n正文\n",
                encoding="utf-8",
            )
            catalog = SkillCatalog([root])
            self.assertEqual(catalog.names(), ())

    def test_catalog_keeps_first_duplicate_name(self):
        """同名技能保留排序后的第一个定义。"""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _write_skill(root / "a", "demo", "第一个", "A")
            _write_skill(root / "b", "demo", "第二个", "B")
            catalog = SkillCatalog([root])
            self.assertEqual(catalog.names(), ("demo",))
            meta = catalog.get("demo")
            assert meta is not None
            self.assertEqual(meta.description, "第一个")
            self.assertEqual(catalog.body("demo"), "A")

    def test_catalog_ignores_file_outside_root(self):
        """解析后越出根目录的 SKILL.md 会被忽略。"""
        with tempfile.TemporaryDirectory() as temp, tempfile.TemporaryDirectory() as outside:
            root = Path(temp)
            outside_file = Path(outside) / "SKILL.md"
            outside_file.write_text(
                "---\nname: escape\ndescription: x\n---\n正文\n",
                encoding="utf-8",
            )
            catalog = SkillCatalog([root])
            catalog._load_skill(outside_file, catalog.roots[0])
            self.assertEqual(catalog.names(), ())


class SkillRuntimeTest(unittest.TestCase):
    """激活状态、角色授权与工具白名单。"""

    def _catalog(self, root: Path) -> SkillCatalog:
        """创建包含普通/禁用/受限技能的目录。"""
        _write_skill(root, "negotiation", "谈判", "先听后说。")
        _write_skill(root, "secret", "秘密", "只在宿主命令下使用。", disabled=True)
        _write_skill(
            root,
            "recall-only",
            "只读",
            "只允许 recall。",
            allowed_tools=("recall",),
        )
        return SkillCatalog([root])

    def test_runtime_enforces_role_and_disabled_rules(self):
        """未授权与禁用技能不能由模型激活。"""
        with tempfile.TemporaryDirectory() as temp:
            catalog = self._catalog(Path(temp))
            runtime = SkillRuntime(
                catalog, roles={"npc": ["negotiation"]}
            )
            self.assertEqual(
                [meta.name for meta in runtime.available("npc")],
                ["negotiation"],
            )
            with self.assertRaises(ValueError):
                runtime.activate("npc", "recall-only")
            with self.assertRaises(ValueError):
                runtime.activate("npc", "unknown")
            runtime_full = SkillRuntime(
                catalog, roles={"npc": ["negotiation", "secret"]}
            )
            with self.assertRaises(ValueError):
                runtime_full.activate("npc", "secret")
            runtime_full.activate("npc", "secret", explicit=True)
            self.assertEqual(runtime_full.active_names("npc"), ("secret",))
            runtime_full.begin_turn("npc")
            self.assertEqual(runtime_full.active_names("npc"), ("secret",))
            runtime_full.deactivate("npc", "secret")
            self.assertEqual(runtime_full.active_names("npc"), ())

    def test_allowed_tools_is_only_restriction_for_declaring_skill(self):
        """声明 allowed-tools 的技能激活后只放行并集与 read_skill。"""
        with tempfile.TemporaryDirectory() as temp:
            catalog = self._catalog(Path(temp))
            runtime = SkillRuntime(
                catalog, roles={"npc": ["negotiation", "recall-only"]}
            )
            self.assertIsNone(runtime.allowed_tools("npc"))
            runtime.activate("npc", "recall-only")
            self.assertEqual(
                runtime.allowed_tools("npc"),
                frozenset({READ_SKILL_TOOL, "recall"}),
            )
            runtime.activate("npc", "negotiation")
            self.assertEqual(
                runtime.allowed_tools("npc"),
                frozenset({READ_SKILL_TOOL, "recall"}),
            )
            runtime.begin_turn("npc")
            self.assertEqual(runtime.active_names("npc"), ())
            self.assertIsNone(runtime.allowed_tools("npc"))

    def test_runtime_limits_active_skills(self):
        """同时激活数量受 max_active 限制。"""
        with tempfile.TemporaryDirectory() as temp:
            catalog = self._catalog(Path(temp))
            runtime = SkillRuntime(
                catalog,
                roles={"npc": ["negotiation", "recall-only"]},
                max_active=1,
            )
            runtime.activate("npc", "negotiation")
            with self.assertRaises(ValueError):
                runtime.activate("npc", "recall-only")

    def test_runtime_none_role_is_isolated_from_other_roles(self):
        """单个角色的全量授权不会放宽其他角色或未配置角色。"""
        with tempfile.TemporaryDirectory() as temp:
            catalog = self._catalog(Path(temp))
            runtime = SkillRuntime(
                catalog,
                roles={"all": None, "restricted": ["negotiation"]},
            )
            self.assertEqual(
                tuple(meta.name for meta in runtime.available("all")),
                catalog.names(),
            )
            self.assertEqual(
                [meta.name for meta in runtime.available("restricted")],
                ["negotiation"],
            )
            self.assertEqual(runtime.available("missing"), ())
            with self.assertRaises(ValueError):
                runtime.activate("restricted", "recall-only")


class SkillContributorTest(unittest.TestCase):
    """索引与正文来源的上下文注入。"""

    def test_index_and_body_are_separate(self):
        """未激活时只有索引；激活后正文才出现。"""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _write_skill(root, "negotiation", "谈判", "先听后说。")
            _write_skill(root, "secret", "秘密", "隐藏正文。", disabled=True)
            catalog = SkillCatalog([root])
            runtime = SkillRuntime(catalog, roles={"npc": ["negotiation", "secret"]})
            role = SimpleNamespace(id="npc")
            index = SkillIndexContributor(runtime)
            body = SkillBodyContributor(runtime)
            index_messages = index.render(role, {})
            self.assertEqual(len(index_messages), 1)
            self.assertIn("negotiation", index_messages[0].content)
            self.assertNotIn("secret", index_messages[0].content)
            self.assertNotIn("先听后说", index_messages[0].content)
            self.assertEqual(body.render(role, {}), [])
            runtime.activate("npc", "negotiation")
            body_messages = body.render(role, {})
            self.assertEqual(len(body_messages), 1)
            self.assertIn("先听后说", body_messages[0].content)
            self.assertEqual(body.trust, TrustLevel.SYSTEM)

    def test_disabled_skill_can_be_host_activated(self):
        """禁用技能可由宿主显式激活并跨 TurnStarted 保留。"""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _write_skill(root, "secret", "秘密", "隐藏正文。", disabled=True)
            catalog = SkillCatalog([root])
            runtime = SkillRuntime(catalog, roles={"npc": ["secret"]})
            runtime.activate("npc", "secret", explicit=True)
            runtime.begin_turn("npc")
            role = SimpleNamespace(id="npc")
            messages = SkillBodyContributor(runtime).render(role, {})
            self.assertIn("隐藏正文", messages[0].content)


class SkillTemplateTest(unittest.TestCase):
    """模板扫描与参数展开。"""

    def test_template_catalog_expands_arguments(self):
        """模板命令按 shell 参数展开并支持默认值与切片。"""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "review.md").write_text(
                "---\n"
                "description: Review changes\n"
                "argument-hint: \"[focus]\"\n"
                "---\n"
                "Focus ${1:-correctness}; all $@; rest ${@:2}; slice ${@:1:2}.\n",
                encoding="utf-8",
            )
            catalog = TemplateCatalog(root)
            self.assertEqual(catalog.names(), ("review",))
            rendered = catalog.render(
                "review", '"API compatibility" security'
            )
            self.assertIn("Focus API compatibility", rendered)
            self.assertIn(
                "all API compatibility security", rendered
            )
            self.assertIn("rest security", rendered)
            self.assertIn("slice API compatibility security", rendered)

    def test_expand_template_handles_missing_values(self):
        """缺失参数使用空值或默认值。"""
        self.assertEqual(
            expand_template("$1/${2:-x}/$@/${@:3}", ["a"]),
            "a/x/a/",
        )

    def test_expand_template_does_not_reprocess_argument_text(self):
        """参数值与默认值中的占位符不会被第二次展开。"""
        self.assertEqual(expand_template("$@", ["$1", "x"]), "$1 x")
        self.assertEqual(expand_template("${1:-$2}", []), "$2")
        self.assertEqual(expand_template("$1", ["$2"]), "$2")


class _SkillProvider:
    """按脚本依次返回工具调用与最终台词，并记录请求。"""

    def __init__(self) -> None:
        """初始化响应脚本与请求快照。"""
        self.requests: list[LLMRequest] = []
        self._responses = [
            json.dumps(
                {
                    "say": None,
                    "actions": [],
                    "tools": [
                        {
                            "name": READ_SKILL_TOOL,
                            "arguments": {"name": "negotiation"},
                            "call_id": "call:skill",
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {
                    "say": None,
                    "actions": [],
                    "tools": [
                        {
                            "name": "look",
                            "arguments": {},
                            "call_id": "call:look",
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {"say": "好，我们谈谈。", "actions": []},
                ensure_ascii=False,
            ),
        ]

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """记录请求并返回下一条脚本响应。"""
        self.requests.append(request)
        text = (
            self._responses.pop(0)
            if self._responses
            else json.dumps({"say": "结束", "actions": []}, ensure_ascii=False)
        )
        return LLMResponse(text=text, model="scripted")


class SkillPipelineTest(unittest.IsolatedAsyncioTestCase):
    """在真实 Pipeline 中验证按需正文与工具闸门。"""

    async def test_skill_loads_body_and_blocks_unlisted_tool(self):
        """read_skill 后正文进入下一请求，未列入 allowed-tools 的工具被拒绝。"""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _write_skill(
                root,
                "negotiation",
                "谈判",
                "先让对方说出底线，再做让步。",
                allowed_tools=(READ_SKILL_TOOL,),
            )
            provider = _SkillProvider()
            tools = ToolRegistry()
            look_calls: list[ToolCall] = []

            def look(call: ToolCall, role_id: str) -> ToolResult:
                """记录被执行的只读工具调用。"""
                look_calls.append(call)
                return ToolResult(call.call_id, True, {"view": "square"})

            tools.register(
                "look",
                look,
                description="观察周围",
                schema={"type": "object", "properties": {}},
            )
            store = MemoryRecordStore()
            game = TextGame({"npc": "Npc"})
            pipeline = Pipeline(
                llm_provider=provider,
                context_builder=ContextBuilder(),
                record_store=store,
                game_input=None,
                game_output=game,
                tool_registry=tools,
            )
            plugin = SkillPlugin(
                pipeline,
                [root],
                roles={"npc": ["negotiation"]},
            ).install()
            try:
                await pipeline.open_role(
                    RoleCard("npc", "Npc"),
                    configs={"tool": {"allowed": [READ_SKILL_TOOL, "look"]}},
                )
                result = await pipeline.perceive_role(
                    "npc",
                    {"text": "帮我谈判"},
                    message_role="user",
                    activation=Activation.FORCE,
                )
                await pipeline.wait_idle()
            finally:
                plugin.close()
                await pipeline.close()
            self.assertIsNotNone(result)
            self.assertEqual(look_calls, [])
            self.assertEqual(len(provider.requests), 3)
            first = "\n".join(m.content for m in provider.requests[0].messages)
            second = "\n".join(m.content for m in provider.requests[1].messages)
            third = "\n".join(m.content for m in provider.requests[2].messages)
            self.assertNotIn("[技能说明：negotiation]", first)
            self.assertIn("[技能说明：negotiation]", second)
            self.assertIn("先让对方说出底线", second)
            self.assertIn("gate", third)


if __name__ == "__main__":
    unittest.main()
