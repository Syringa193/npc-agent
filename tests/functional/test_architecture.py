"""导入边界护栏：合同模块是层内叶子；适配器只可 import 合同模块。

框架直接位于仓库根：conversation / inbound / interfaces / outbound / pipeline。
conversation 拥有全部中性合同（types/actions/turn_events/events/hook_bus），
适配器可以 import 合同模块以构造和读取数据，但不能 import 实现模块
（runtime/role/plugins 等）——读写入口仍是 facade。内层永不 import 外层。
执行机制收在 conversation/runtime/ 包，护栏用包前缀守护；TYPE_CHECKING 下的
纯类型导入不构成运行时依赖。tests/ 是开发者测试套件，不在本护栏范围内。
"""

import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# 框架的顶层包；仓库根的其它目录（tests/docs）不属于框架。
FRAMEWORK_PACKAGES = ("conversation", "inbound", "interfaces", "outbound", "pipeline")

# conversation 根的中性合同模块：适配器可 import，层内子域也可依赖。
_CONTRACT_MODULES = (
    "conversation.types",
    "conversation.actions",
    "conversation.turn_events",
    "conversation.events",
    "conversation.hook_bus",
)

_CONTRACT_FILES = frozenset(
    module.replace(".", "/") + ".py" for module in _CONTRACT_MODULES
)

# 执行机制包：门面、节点外壳、回合执行、输出、视图。
_RUNTIME_PACKAGE = "conversation.runtime"

# 复杂扩展包：只可依赖合同模块、runtime/scheduler 基类与 role 只读类型。
_EXTENSION_PACKAGE = "conversation.extension"
_SCHEDULER_PACKAGE = "conversation.scheduler"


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
        """graph 不依赖 scheduler/role/plugins/runtime 包（可用合同模块）。"""
        self.assertClean(
            lambda rel: rel.startswith("conversation/graph/"),
            _under(
                "conversation.scheduler",
                "conversation.role",
                "conversation.plugins",
                _RUNTIME_PACKAGE,
            ),
        )

    def test_scheduler_is_isolated(self):
        """scheduler 不依赖 graph/role/plugins/runtime 包（可用合同模块）。"""
        self.assertClean(
            lambda rel: rel.startswith("conversation/scheduler/"),
            _under(
                "conversation.graph",
                "conversation.role",
                "conversation.plugins",
                _RUNTIME_PACKAGE,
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

    def test_plugins_do_not_import_runtime(self):
        """plugins 不依赖 runtime 包（runtime import plugins，反向会循环）。

        plugins 可用合同模块/graph/role 只读接口类型（role 不反向 import
        plugins，故 plugins→role 无环）。
        """
        self.assertClean(
            lambda rel: rel.startswith("conversation/plugins/"),
            _under(_RUNTIME_PACKAGE),
        )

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
        """extension 只可依赖合同模块、runtime/scheduler 基类与 role 只读类型。"""
        self.assertClean(
            lambda rel: rel.startswith("conversation/extension/"),
            _outside(
                _EXTENSION_PACKAGE,
                _RUNTIME_PACKAGE,
                _SCHEDULER_PACKAGE,
                "conversation.role.types",
                *_CONTRACT_MODULES,
            ),
        )
