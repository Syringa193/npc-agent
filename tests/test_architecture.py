"""导入边界回归：类型与实现只在允许的方向流动。

规则：
- shared 只依赖自己（跨膜数据面与观测）；
- conversation 不依赖 interfaces/inbound/outbound/pipeline；
- graph/scheduler/role 互不依赖，也不依赖 runtime/plugins；
- plugins 不依赖 role/runtime；role/hooks 不依赖 plugins；
- interfaces/inbound/outbound 只依赖 shared 与各自层。
"""

import ast
import unittest
from pathlib import Path

PKG = Path(__file__).resolve().parent.parent / "npc_agent"


def _module_name(path: Path, import_node: ast.ImportFrom) -> str | None:
    if not import_node.level:
        return import_node.module
    package = list(path.relative_to(PKG).parts[:-1])
    base = package[: len(package) - (import_node.level - 1)]
    if import_node.module:
        base += import_node.module.split(".")
    return "npc_agent." + ".".join(base)


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for ast_node in ast.walk(tree):
        if isinstance(ast_node, ast.ImportFrom):
            module = _module_name(path, ast_node)
            if module and module.startswith("npc_agent"):
                found.add(module)
        elif isinstance(ast_node, ast.Import):
            found.update(
                alias.name
                for alias in ast_node.names
                if alias.name.startswith("npc_agent")
            )
    return found


def _files(*parts: str) -> list[Path]:
    return sorted(PKG.joinpath(*parts).rglob("*.py"))


class ImportBoundaryTest(unittest.TestCase):
    def assert_only_allowed(self, files, allowed: tuple[str, ...]) -> None:
        for path in files:
            for module in _imports(path):
                if not module.startswith(allowed):
                    self.fail(
                        f"{path.relative_to(PKG)} 导入了 {module}，"
                        f"只允许 {allowed}"
                    )

    def assert_not_imported(self, files, forbidden: tuple[str, ...]) -> None:
        for path in files:
            for module in _imports(path):
                if module.startswith(forbidden):
                    self.fail(
                        f"{path.relative_to(PKG)} 不应导入 {module}"
                    )

    def test_shared_is_self_contained(self):
        self.assert_only_allowed(_files("shared"), ("npc_agent.shared",))

    def test_conversation_does_not_import_outer_layers(self):
        self.assert_not_imported(
            _files("conversation"),
            (
                "npc_agent.interfaces",
                "npc_agent.inbound",
                "npc_agent.outbound",
                "npc_agent.pipeline",
            ),
        )

    def test_graph_scheduler_role_are_mutually_independent(self):
        domains = ("graph", "scheduler", "role")
        for name in domains:
            forbidden = tuple(
                f"npc_agent.conversation.{other}"
                for other in domains
                if other != name
            ) + (
                "npc_agent.conversation.runtime",
                "npc_agent.conversation.plugins",
            )
            self.assert_not_imported(_files("conversation", name), forbidden)

    def test_surface_plugins_do_not_reach_role_or_runtime(self):
        self.assert_not_imported(
            _files("conversation", "plugins"),
            (
                "npc_agent.conversation.role",
                "npc_agent.conversation.runtime",
            ),
        )

    def test_role_hooks_do_not_reach_surface_or_core_domains(self):
        self.assert_not_imported(
            _files("conversation", "role", "hooks"),
            (
                "npc_agent.conversation.plugins",
                "npc_agent.conversation.graph",
                "npc_agent.conversation.scheduler",
                "npc_agent.conversation.runtime",
            ),
        )

    def test_interfaces_layer_depends_only_on_shared(self):
        self.assert_only_allowed(
            _files("interfaces"),
            ("npc_agent.shared", "npc_agent.interfaces"),
        )

    def test_inbound_depends_only_on_shared(self):
        self.assert_only_allowed(
            _files("inbound"),
            ("npc_agent.shared", "npc_agent.inbound"),
        )

    def test_outbound_depends_only_on_interfaces_and_shared(self):
        self.assert_only_allowed(
            _files("outbound"),
            (
                "npc_agent.shared",
                "npc_agent.interfaces",
                "npc_agent.outbound",
            ),
        )


if __name__ == "__main__":
    unittest.main()
