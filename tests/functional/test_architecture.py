"""导入边界护栏：依赖只允许上层 → 下层，role 是对话层的最内层。

框架直接位于仓库根：pipeline（最外层）→ interfaces/inbound/outbound →
conversation → role。共用类型定义在下层（role 与 conversation 共用归 role，
conversation 与适配器共用归 conversation），由上层反向引用。适配器可以 import
conversation / role 的合同模块以构造和读取数据，但不能 import 实现模块
（runtime/role 实现/plugins 等）——读写入口仍是 facade。role 不得 import
conversation 其他模块；conversation 不得 import 适配器或 pipeline。
执行机制收在 conversation/runtime/ 包，护栏用包前缀守护；extension 可用 graph
作用域但不得依赖 graph 通信实现或反向被核心依赖；TYPE_CHECKING 下的纯类型导入
不构成运行时依赖。tests/ 是开发者测试套件，不在本护栏范围内。
"""

import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# 框架的顶层包；仓库根的其它目录（tests/docs）不属于框架。
FRAMEWORK_PACKAGES = ("conversation", "inbound", "interfaces", "outbound", "pipeline")

# 跨层合同模块：role 合同是更下层，conversation 根合同在其上；适配器可 import。
_CONTRACT_MODULES = (
    "conversation.role.types",
    "conversation.role.protocols",
    "conversation.role.hooks.hook_bus",
    "conversation.types",
    "conversation.event_stream",
    "conversation.actions",
    "conversation.turn_events",
)

_CONTRACT_FILES = frozenset(
    module.replace(".", "/") + ".py" for module in _CONTRACT_MODULES
)

# 执行机制包：门面、节点外壳、回合执行、输出、视图。
_RUNTIME_PACKAGE = "conversation.runtime"

# 复杂扩展包：只可依赖合同模块、runtime/scheduler 基类、图作用域与 role 只读类型。
_EXTENSION_PACKAGE = "conversation.extension"
_SCHEDULER_PACKAGE = "conversation.scheduler"
_GRAPH_SCOPE_PACKAGE = "conversation.graph.subgraph"


def _imports(path: Path, include_type_checking: bool = False) -> list[str]:
    """产出文件里的绝对导入模块名；默认跳过 TYPE_CHECKING 块。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: list[str] = []

    def walk(node: ast.AST, in_type_checking: bool) -> None:
        """递归收集导入，并跟踪是否位于 TYPE_CHECKING 分支内。"""
        if isinstance(node, ast.If):
            is_tc = (
                isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING"
            ) or (
                isinstance(node.test, ast.Attribute)
                and node.test.attr == "TYPE_CHECKING"
            )
            for child in node.body:
                walk(child, in_type_checking or is_tc)
            for child in node.orelse:
                walk(child, in_type_checking)
            return
        if isinstance(node, ast.ImportFrom) and node.module:
            if include_type_checking or not in_type_checking:
                found.append(node.module)
        elif isinstance(node, ast.Import):
            if include_type_checking or not in_type_checking:
                found.extend(alias.name for alias in node.names)
        for child in ast.iter_child_nodes(node):
            walk(child, in_type_checking)

    walk(tree, False)
    return found


def _is_framework(module: str) -> bool:
    """模块是否属于本框架的顶层包。"""
    return module.split(".")[0] in FRAMEWORK_PACKAGES


def _violations(path_filter, module_filter) -> list[tuple[str, str]]:
    """返回 (相对路径, 违规模块) 列表；只扫描框架包。"""
    found: list[tuple[str, str]] = []
    for package in FRAMEWORK_PACKAGES:
        for path in (ROOT / package).rglob("*.py"):
            rel = path.relative_to(ROOT).as_posix()
            if not path_filter(rel):
                continue
            for module in _imports(path):
                if module_filter(module):
                    found.append((rel, module))
    return found


def _outside(*allowed: str):
    """模块属于框架但不在白名单模块/包内。"""

    def check(module: str) -> bool:
        """判断模块是否属于框架但不在白名单内。"""
        if not _is_framework(module):
            return False
        return not any(
            module == package or module.startswith(package + ".")
            for package in allowed
        )

    return check


def _under(*prefixes: str):
    """模块等于某前缀或落在其子包内。"""

    def check(module: str) -> bool:
        """判断模块是否等于某个前缀或落在其子模块内。"""
        return any(
            module == p or module.startswith(p + ".") for p in prefixes
        )

    return check


def _is_contract_file(rel: str) -> bool:
    """判断相对路径是否属于 conversation 根合同模块。"""
    return rel in _CONTRACT_FILES


def _role_implementation(module: str) -> bool:
    """判断模块是否为 role 实现（合同模块除外）。"""
    return _under("conversation.role")(module) and module not in _CONTRACT_MODULES


class ArchitectureTest(unittest.TestCase):
    """依赖方向由本测试守护。"""

    def assertClean(self, path_filter, module_filter) -> None:
        """断言没有违规导入。"""
        self.assertEqual(_violations(path_filter, module_filter), [])

    def test_contract_modules_are_leaf(self):
        """合同模块只依赖合同模块，不拖入实现或子域。"""
        self.assertClean(_is_contract_file, _outside(*_CONTRACT_MODULES))

    def test_interfaces_import_only_contracts(self):
        """interfaces 只依赖合同模块 + 自身，不碰实现。"""
        self.assertClean(
            lambda rel: rel.startswith("interfaces/"),
            _outside("interfaces", *_CONTRACT_MODULES),
        )

    def test_inbound_import_only_contracts(self):
        """inbound 只依赖合同模块 + 自身，不碰实现。"""
        self.assertClean(
            lambda rel: rel.startswith("inbound/"),
            _outside("inbound", *_CONTRACT_MODULES),
        )

    def test_outbound_import_only_contracts(self):
        """outbound 只依赖合同模块 + interfaces + 自身，不碰实现。"""
        self.assertClean(
            lambda rel: rel.startswith("outbound/"),
            _outside(
                "outbound",
                "interfaces",
                *_CONTRACT_MODULES,
            ),
        )

    def test_conversation_does_not_depend_on_port_layers(self):
        """对话层不依赖接口/输入/输出/组合根。"""
        self.assertClean(
            lambda rel: rel.startswith("conversation/"),
            _under("interfaces", "inbound", "outbound", "pipeline"),
        )

    def test_graph_is_isolated(self):
        """graph 不依赖 scheduler/plugins/runtime 或 role 实现（可用合同模块）。"""
        forbidden = _under(
            "conversation.scheduler",
            "conversation.plugins",
            _RUNTIME_PACKAGE,
        )
        self.assertClean(
            lambda rel: rel.startswith("conversation/graph/"),
            lambda module: forbidden(module) or _role_implementation(module),
        )

    def test_scheduler_is_isolated(self):
        """scheduler 只依赖 scheduler 与合同模块，不碰其它子域实现。"""
        self.assertClean(
            lambda rel: rel.startswith("conversation/scheduler/"),
            _outside("conversation.scheduler", *_CONTRACT_MODULES),
        )

    def test_role_does_not_import_conversation(self):
        """role 是最内层，只依赖 role 自身，不得 import conversation。"""
        self.assertClean(
            lambda rel: rel.startswith("conversation/role/"),
            lambda module: (
                (module == "conversation" or module.startswith("conversation."))
                and not (
                    module == "conversation.role"
                    or module.startswith("conversation.role.")
                )
            ),
        )

    def test_role_domain_is_isolated(self):
        """role 域不依赖 graph/scheduler/plugins/runtime 包（可用合同模块）。"""
        self.assertClean(
            lambda rel: rel.startswith("conversation/role/"),
            _under(
                "conversation.graph",
                "conversation.scheduler",
                "conversation.plugins",
                _RUNTIME_PACKAGE,
            ),
        )

    def test_role_subfolders_are_isolated(self):
        """role 子域只依赖合同与显式允许的 hooks 注册入口。"""
        areas = {"agent", "context", "provider", "store", "hooks"}
        allowed = {
            "agent": {"conversation.role.hooks.api"},
            "context": set(),
            "provider": set(),
            "store": {"conversation.role.hooks.api"},
            "hooks": set(),
        }
        violations = []
        for area in areas:
            for path in (ROOT / "conversation" / "role" / area).rglob("*.py"):
                for module in _imports(path):
                    parts = module.split(".")
                    if len(parts) < 4 or parts[:2] != ["conversation", "role"]:
                        continue
                    target = parts[2]
                    if target not in areas or target == area:
                        continue
                    if not any(
                        module == prefix or module.startswith(prefix + ".")
                        for prefix in allowed[area]
                    ):
                        violations.append(
                            (path.relative_to(ROOT).as_posix(), module)
                        )
        self.assertEqual(violations, [])

    def test_role_core_does_not_import_replaceable_implementations(self):
        """role 核心只装配 agent/hooks，不直接依赖 context/provider/store 实现。"""
        core_files = [
            ROOT / "conversation" / "role" / name
            for name in ("role.py", "services.py", "manager.py", "types.py", "protocols.py")
        ]
        violations = []
        for path in core_files:
            for module in _imports(path):
                if any(
                    module == prefix or module.startswith(prefix + ".")
                    for prefix in (
                        "conversation.role.context",
                        "conversation.role.provider",
                        "conversation.role.store",
                    )
                ):
                    violations.append((path.relative_to(ROOT).as_posix(), module))
        self.assertEqual(violations, [])

    def test_pipeline_does_not_import_context_implementation(self):
        """默认装配层不直接依赖 context 实现。"""
        self.assertClean(
            lambda rel: rel.startswith("pipeline/"),
            _under("conversation.role.context"),
        )

    def test_store_package_does_not_eager_import_json_store(self):
        """导入 store 文件工具不会连带初始化 JSON 存档实现。"""
        path = ROOT / "conversation" / "role" / "store" / "__init__.py"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        modules = [
            node.module
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
        ]
        self.assertNotIn("json_store", modules)

    def test_runtime_accesses_roles_only_through_manager(self):
        """runtime 不依赖 Role 实现，角色管理器也不对外返回活 Role。"""
        self.assertClean(
            lambda rel: rel.startswith("conversation/runtime/"),
            _under("conversation.role.role"),
        )
        tree = ast.parse(
            (ROOT / "conversation/role/manager.py").read_text(encoding="utf-8")
        )
        manager = next(
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == "RoleManager"
        )
        public_methods = {
            node.name: node
            for node in manager.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and not node.name.startswith("_")
        }
        self.assertNotIn("get", public_methods)
        for method in public_methods.values():
            annotations = [method.returns]
            annotations.extend(arg.annotation for arg in method.args.args)
            annotations.extend(arg.annotation for arg in method.args.kwonlyargs)
            if method.args.vararg is not None:
                annotations.append(method.args.vararg.annotation)
            if method.args.kwarg is not None:
                annotations.append(method.args.kwarg.annotation)
            for annotation in annotations:
                if annotation is not None:
                    self.assertFalse(
                        any(
                            isinstance(node, ast.Name) and node.id == "Role"
                            for node in ast.walk(annotation)
                        ),
                        f"RoleManager.{method.name} 的公共签名不能暴露活 Role",
                    )

    def test_role_protocols_are_centralized(self):
        """角色层 Protocol 只允许定义在 role/protocols.py。"""
        misplaced = []
        for path in (ROOT / "conversation/role").rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.ClassDef):
                    continue
                uses_protocol = any(
                    (isinstance(base, ast.Name) and base.id == "Protocol")
                    or (
                        isinstance(base, ast.Attribute)
                        and base.attr == "Protocol"
                    )
                    for base in node.bases
                )
                if uses_protocol and path.relative_to(ROOT).as_posix() != (
                    "conversation/role/protocols.py"
                ):
                    misplaced.append(path.relative_to(ROOT).as_posix())
        self.assertEqual(misplaced, [])

    def test_module_basenames_are_unique(self):
        """除结构入口外，全项目 Python 模块 basename 不得重复。"""
        allowed = {"__init__.py", "__main__.py", "api.py", "types.py"}
        seen: dict[str, list[str]] = {}
        for path in ROOT.rglob("*.py"):
            if any(part in {"__pycache__", ".git"} for part in path.parts):
                continue
            seen.setdefault(path.name, []).append(
                path.relative_to(ROOT).as_posix()
            )
        duplicates = {
            name: paths
            for name, paths in seen.items()
            if name not in allowed and len(paths) > 1
        }
        self.assertEqual(duplicates, {})

    def test_plugins_do_not_import_runtime(self):
        """plugins 不依赖 runtime 包（runtime import plugins，反向会循环）。

        plugins 可用合同模块/graph/role 只读接口类型（role 不反向 import
        plugins，故 plugins→role 无环）。
        """
        self.assertClean(
            lambda rel: rel.startswith("conversation/plugins/"),
            _under(_RUNTIME_PACKAGE),
        )

    def test_plugins_have_no_default_instances(self):
        """plugins 只保留开发规范与工具，不存放当前项目的默认实例。"""
        self.assertFalse((ROOT / "conversation/plugins/defaults").exists())

    def test_core_does_not_import_extension(self):
        """extension 是外层扩展，runtime/role/plugins 等不能反向依赖它。"""
        self.assertClean(
            lambda rel: (
                rel.startswith("conversation/")
                and not rel.startswith("conversation/extension/")
            ),
            _under(_EXTENSION_PACKAGE),
        )

    def test_extension_imports_are_restricted(self):
        """extension 可依赖合同模块、runtime/scheduler 基类与图作用域。"""
        self.assertClean(
            lambda rel: rel.startswith("conversation/extension/"),
            _outside(
                _EXTENSION_PACKAGE,
                _RUNTIME_PACKAGE,
                _SCHEDULER_PACKAGE,
                _GRAPH_SCOPE_PACKAGE,
                *_CONTRACT_MODULES,
            ),
        )
