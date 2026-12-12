"""导入边界护栏：依赖只允许上层 → 下层，role 是对话层的最内层。

框架直接位于仓库根：pipeline（最外层）→ interfaces/inbound/outbound →
conversation → role。共用类型定义在下层（role 与 conversation 共用归 role，
conversation 与适配器共用归 conversation），由上层反向引用。适配器可以 import
conversation / role 的合同模块以构造和读取数据，但不能 import 实现模块
（runtime/role 实现/plugins 等）——读写入口仍是 facade。游戏与 Studio 作为
宿主只依赖 pipeline SDK；插件作者仍可直接 import conversation 合同模块。
role 不得 import conversation 其他模块；conversation 不得 import 适配器或
pipeline。
执行机制收在 conversation/runtime/ 包，护栏用包前缀守护；meeting 与 runtime 齐平，
可用 runtime/scheduler 与 graph 作用域但不得依赖 graph 通信实现，其他核心代码
不得反向依赖 meeting。TYPE_CHECKING 下的纯类型导入不构成运行时依赖。tests/ 是
开发者测试套件，不在本护栏范围内。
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
    "conversation.actions",
    "conversation.turn_events",
)

_CONTRACT_FILES = frozenset(
    module.replace(".", "/") + ".py" for module in _CONTRACT_MODULES
)

# 执行机制包：门面、节点外壳、回合执行、输出、视图。
_RUNTIME_PACKAGE = "conversation.runtime"

# 主体会话包：与 runtime 齐平，只可依赖合同模块、runtime/scheduler 与图作用域。
_MEETING_PACKAGE = "conversation.meeting"
_SCHEDULER_PACKAGE = "conversation.scheduler"
_GRAPH_SCOPE_PACKAGE = "conversation.graph.subgraph"


def _relative_module(path: Path, node: ast.ImportFrom) -> str | None:
    """把相对导入还原成绝对模块名；越界或无法解析时返回 None。"""
    container = list(path.relative_to(ROOT).with_suffix("").parts[:-1])
    depth = node.level - 1
    if depth > len(container):
        return None
    if depth:
        container = container[:-depth]
    if not container:
        return None
    base = ".".join(container)
    return f"{base}.{node.module}" if node.module else base


def _imports(path: Path, include_type_checking: bool = False) -> list[str]:
    """产出文件里的绝对导入模块名；默认跳过 TYPE_CHECKING 块。

    相对导入按文件所在包还原为绝对模块名，避免用 `from ..runtime import X`
    绕过按绝对模块名匹配的边界护栏。
    """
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
        if isinstance(node, ast.ImportFrom):
            if include_type_checking or not in_type_checking:
                module = (
                    _relative_module(path, node)
                    if node.level
                    else node.module
                )
                if module:
                    found.append(module)
                    if node.level and node.module is None:
                        found.extend(
                            f"{module}.{alias.name}"
                            for alias in node.names
                            if alias.name != "*"
                        )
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

    def test_relative_imports_are_resolved_to_absolute_modules(self):
        """相对导入必须还原为绝对名，否则边界匹配会被绕过。"""
        path = ROOT / "conversation" / "role" / "context" / "builder.py"
        imports = _imports(path)
        self.assertIn("conversation.role.context.render", imports)

    def test_conversation_layer_boundaries(self):
        """合同模块保持叶子，对话层不依赖适配层或组合根。"""
        self.assertClean(_is_contract_file, _outside(*_CONTRACT_MODULES))
        self.assertClean(
            lambda rel: rel.startswith("conversation/"),
            _under("interfaces", "inbound", "outbound", "pipeline"),
        )

    def test_adapter_layers_import_only_contracts(self):
        """适配层只依赖合同与显式允许的相邻层，不碰对话实现。"""
        layers = (
            ("interfaces/", ("interfaces",)),
            ("inbound/", ("inbound",)),
            ("outbound/", ("outbound", "interfaces")),
        )
        for prefix, allowed in layers:
            with self.subTest(layer=prefix):
                self.assertClean(
                    lambda rel, prefix=prefix: rel.startswith(prefix),
                    _outside(*allowed, *_CONTRACT_MODULES),
                )

    def test_pipeline_uses_runtime_for_graph_activation_scheduler(self):
        """Pipeline 不直接依赖 graph/activation/scheduler 实现模块。"""
        self.assertClean(
            lambda rel: rel.startswith("pipeline/"),
            _under(
                "conversation.graph",
                "conversation.activation",
                "conversation.scheduler",
            ),
        )

    def test_conversation_subdomains_are_isolated(self):
        """graph、scheduler 与 plugins 不反向依赖执行机制或角色实现。"""
        graph_forbidden = _under(
            "conversation.scheduler",
            "conversation.plugins",
            _RUNTIME_PACKAGE,
        )
        self.assertClean(
            lambda rel: rel.startswith("conversation/graph/"),
            lambda module: graph_forbidden(module) or _role_implementation(module),
        )
        self.assertClean(
            lambda rel: rel.startswith("conversation/scheduler/"),
            _outside("conversation.scheduler", *_CONTRACT_MODULES),
        )
        self.assertClean(
            lambda rel: rel.startswith("conversation/plugins/"),
            _under(_RUNTIME_PACKAGE),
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

    def test_replaceable_implementations_are_injected(self):
        """role 核心与默认装配层不直接依赖 context/provider/store 实现。"""
        core_files = [
            ROOT / "conversation" / "role" / name
            for name in (
                "role.py",
                "manager.py",
                "types.py",
                "services.py",
                "protocols.py",
            )
        ]
        violations = []
        for path in core_files:
            for module in _imports(path):
                if module.endswith(".base"):
                    continue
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
        self.assertClean(
            lambda rel: (
                rel.startswith("pipeline/")
                and rel != "pipeline/factories.py"
            ),
            lambda module: _under("conversation.role.context")(module)
            and not module.endswith(".base"),
        )

    def test_pipeline_api_uses_contracts_only(self):
        """pipeline 的公开合同面不直接依赖对话/角色实现模块。"""
        forbidden = _under(
            "conversation.runtime",
            "conversation.graph",
            "conversation.activation",
            "conversation.scheduler",
            "conversation.meeting",
            "conversation.role.context",
            "conversation.role.provider",
            "conversation.role.store",
            "conversation.role.role",
            "conversation.role.manager",
            "conversation.role.services",
        )
        violations = [
            module
            for module in _imports(ROOT / "pipeline" / "api.py")
            if forbidden(module)
        ]
        self.assertEqual(violations, [])

    def test_pipeline_api_reexports_contract_objects(self):
        """公开面只 re-export 下层对象，观察合同与上下文块保持同一身份。"""
        from conversation.role.types import (
            ContextBlock as SourceBlock,
            ContextBuilt as SourceBuilt,
            ContextPlanItem as SourcePlanItem,
        )
        from conversation.types import (
            InspectionSnapshot as SourceInspection,
        )
        from pipeline import (
            ContextBlock,
            ContextBuilt,
            ContextPlanItem,
            InspectionSnapshot,
        )

        self.assertIs(ContextBlock, SourceBlock)
        self.assertIs(ContextBuilt, SourceBuilt)
        self.assertIs(ContextPlanItem, SourcePlanItem)
        self.assertIs(InspectionSnapshot, SourceInspection)

    def test_pipeline_does_not_import_studio(self):
        """pipeline 是 SDK，不得反向依赖宿主应用。"""
        self.assertClean(
            lambda rel: rel.startswith("pipeline/"),
            _under("studio"),
        )

    def test_studio_imports_pipeline_only(self):
        """Studio 是宿主，只依赖 pipeline SDK，不直连框架内部包。"""
        violations = []
        for path in (ROOT / "studio").rglob("*.py"):
            for module in _imports(path):
                if module.split(".")[0] in (
                    "conversation",
                    "inbound",
                    "outbound",
                    "interfaces",
                ):
                    violations.append(
                        (path.relative_to(ROOT).as_posix(), module)
                    )
        self.assertEqual(violations, [])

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

    def test_role_public_surface_is_curated(self):
        """角色域公共入口只导出合同与门面，内部端口不进入公开面。"""
        import conversation.role as role
        from conversation.role import protocols
        from conversation.role.protocols import (
            ContextProtocol,
            ProviderProtocol,
            StoreProtocol,
        )

        self.assertFalse(hasattr(role, "Role"))
        self.assertEqual(
            set(protocols.__all__),
            {
                "AfterContextBuild",
                "AfterParse",
                "AfterToolCall",
                "BeforeLLMRequest",
                "BeforeToolCall",
                "ContextContributor",
                "ContextProtocol",
                "ProviderProtocol",
                "ResponseParser",
                "ResultRouter",
                "RoleHooksPort",
                "RoleStoreProtocol",
                "StoreProtocol",
                "ToolGateway",
                "ToolLoopContinue",
            },
        )
        self.assertTrue(ContextProtocol and ProviderProtocol and StoreProtocol)

    def test_role_protocols_are_centralized(self):
        """角色层 Protocol 与 ABC 端口集中在 protocols，实现文件不定义接口基类。"""
        misplaced = []
        for path in (ROOT / "conversation/role").rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.ClassDef):
                    continue
                uses_interface = any(
                    (
                        isinstance(base, ast.Name)
                        and base.id in {"ABC", "Protocol"}
                    )
                    or (
                        isinstance(base, ast.Attribute)
                        and base.attr in {"ABC", "Protocol"}
                    )
                    for base in node.bases
                )
                rel = path.relative_to(ROOT).as_posix()
                if uses_interface and rel != "conversation/role/protocols.py":
                    misplaced.append(rel)
        self.assertEqual(misplaced, [])

    def test_core_does_not_import_meeting(self):
        """meeting 是主体会话包，runtime/role/plugins/外层装配不得反向依赖它。"""
        self.assertClean(
            lambda rel: (
                rel.startswith("conversation/")
                and not rel.startswith("conversation/meeting/")
            )
            or rel.startswith("pipeline/")
            or rel.startswith("interfaces/")
            or rel.startswith("inbound/")
            or rel.startswith("outbound/"),
            _under(_MEETING_PACKAGE),
        )

    def test_meeting_imports_are_restricted(self):
        """meeting 可依赖合同模块、runtime/scheduler 基类与图作用域。"""
        self.assertClean(
            lambda rel: rel.startswith("conversation/meeting/"),
            _outside(
                _MEETING_PACKAGE,
                _RUNTIME_PACKAGE,
                _SCHEDULER_PACKAGE,
                _GRAPH_SCOPE_PACKAGE,
                *_CONTRACT_MODULES,
            ),
        )
