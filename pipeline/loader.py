"""插件加载器：文件扫描、manifest、启停、重载、冲突诊断与失败隔离。

约定：插件模块暴露 `setup(api)`，可选 `teardown()`，并用 PLUGIN_KIND 声明
所属层（默认 "surface"）。三层各归其主，加载器按 kind 路由到对应 API：
- "interface"：接口层（Pipeline 管）→ InterfaceAPI（边界闸门 + 事件）；
- "surface"：表层（对话层 runtime 管）→ PluginAPI（节点/边/调度/能力）；
- "role"：角色钩子（role 域管）→ RoleHookAPI（agent 循环内部钩子）。

manifest 是可选的 `PLUGIN_MANIFEST`（或 PLUGIN_NAME/VERSION 等属性），只做
最小兼容检查，不做依赖解析。加载器只负责插件生命周期；注册冲突由 PluginHost
按“先注册者胜”诊断，内置件仍可被首个插件替换。热重载会撤销旧 API 后重新导入；
运行中的 Turn 应在宿主 quiesce（wait_idle）后再触发重载。
"""

from __future__ import annotations

import importlib
import importlib.metadata
import importlib.util
import logging
import platform
import re
import sys
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from conversation.role.store.json_file import atomic_write_json, read_json

log = logging.getLogger(__name__)

_PLUGIN_KINDS = frozenset({"surface", "role", "interface"})
_VERSION_RE = re.compile(r"\d+")


@dataclass(frozen=True)
class PluginManifest:
    """插件的最小声明：身份、种类与兼容范围。"""

    name: str
    version: str = ""
    kind: str = "surface"
    requires_host: str = ""
    requires_python: str = ""


@dataclass
class LoadedPlugin:
    """已加载插件及其独立 API 账本。"""

    manifest: PluginManifest
    path: Path
    module_name: str
    module: object
    api: object


class PluginLoader:
    """插件加载、启停、热重载与状态持久化。

    加载分两阶段：先导入并读取 manifest，再按输入顺序 setup。单个插件失败只
    跳过该插件。禁用插件只导入模块但不 setup；启停状态可写入 JSON 文件。
    """

    def __init__(
        self,
        *,
        api_factory: Any,
        role_api_factory: Any = None,
        interface_api_factory: Any = None,
        disabled: Iterable[str] = (),
        state_path: str | Path | None = None,
    ) -> None:
        """保存三层 API 工厂、禁用集合与可选状态文件。"""
        self._api_factory = api_factory
        self._role_api_factory = role_api_factory
        self._interface_api_factory = interface_api_factory
        self._plugins: dict[str, LoadedPlugin] = {}
        self._known_paths: dict[str, Path] = {}
        self._configs: dict[str, Any] = {}
        self._disabled: set[str] = {
            name for name in disabled if isinstance(name, str) and name
        }
        self._state_path = (
            Path(state_path) if state_path is not None else None
        )
        self._load_state()

    @property
    def loaded_count(self) -> int:
        """已成功加载的插件数量。"""
        return len(self._plugins)

    @property
    def loaded_names(self) -> tuple[str, ...]:
        """已加载插件名。"""
        return tuple(self._plugins)

    @property
    def manifests(self) -> tuple[PluginManifest, ...]:
        """已加载插件的 manifest。"""
        return tuple(plugin.manifest for plugin in self._plugins.values())

    def load_file(
        self, path: str | Path, *, config: Any | None = None
    ) -> bool:
        """加载单个插件文件，返回是否成功。"""
        return self.load_files([path], config=config) == 1

    def load_files(
        self, paths: list[str | Path], *, config: Any | None = None
    ) -> int:
        """导入并激活一批插件，返回成功数量。

        导入失败、缺少 setup、manifest 不兼容、禁用或同名冲突的插件都不进入
        setup 阶段；setup 失败只关闭该插件独立 API，不影响已加载插件。
        """
        staged: list[tuple[Path, str, object, PluginManifest]] = []
        for raw in paths:
            path = Path(raw)
            if not path.exists():
                log.warning("插件文件不存在（已跳过）: %s", path)
                continue
            module_name = f"npc_plugin_{path.stem}_{uuid.uuid4().hex}"
            try:
                cache_path = importlib.util.cache_from_source(str(path))
                try:
                    Path(cache_path).unlink()
                except OSError:
                    pass
                importlib.invalidate_caches()
                spec = importlib.util.spec_from_file_location(module_name, path)
                if spec is None or spec.loader is None:
                    raise ImportError(f"无法加载插件: {path}")
                module = importlib.util.module_from_spec(spec)
                sys.modules[module_name] = module
                spec.loader.exec_module(module)
            except Exception:
                sys.modules.pop(module_name, None)
                log.exception("插件导入失败（已跳过）: %s", path)
                continue
            manifest = self._manifest_for(path, module)
            if manifest is None:
                sys.modules.pop(module_name, None)
                continue
            if manifest.name in self._disabled:
                sys.modules.pop(module_name, None)
                self._known_paths[manifest.name] = path
                self._configs[manifest.name] = config
                log.info("插件已禁用（已跳过 setup）: %s", manifest.name)
                continue
            if manifest.name in self._plugins or any(
                staged_manifest.name == manifest.name
                for _, _, _, staged_manifest in staged
            ):
                sys.modules.pop(module_name, None)
                log.warning(
                    "插件名冲突（先加载者胜）: %s <- %s",
                    manifest.name,
                    path,
                )
                continue
            if not self._compatible(manifest):
                sys.modules.pop(module_name, None)
                continue
            if not callable(getattr(module, "setup", None)):
                sys.modules.pop(module_name, None)
                log.warning("插件没有 setup(api)，已跳过: %s", path)
                continue
            staged.append((path, module_name, module, manifest))

        loaded = 0
        for path, module_name, module, manifest in staged:
            api = self._make_api(manifest.kind)
            if api is None:
                sys.modules.pop(module_name, None)
                log.warning(
                    "插件类型 %r 没有对应 API（已跳过）: %s",
                    manifest.kind,
                    path,
                )
                continue
            try:
                module.setup(api)
                configure = getattr(module, "configure", None)
                if config is not None and callable(configure):
                    configure(config)
            except Exception:
                sys.modules.pop(module_name, None)
                log.exception("插件 setup 失败（已跳过）: %s", path)
                api.close()
                continue
            self._plugins[manifest.name] = LoadedPlugin(
                manifest=manifest,
                path=path,
                module_name=module_name,
                module=module,
                api=api,
            )
            self._known_paths[manifest.name] = path
            self._configs[manifest.name] = config
            loaded += 1
        return loaded

    def load_directory(
        self, directory: str | Path, *, config: Any | None = None
    ) -> int:
        """加载目录下所有非下划线开头的 Python 插件。"""
        root = Path(directory)
        if not root.is_dir():
            log.warning("插件目录不存在: %s", root)
            return 0
        paths = [
            path
            for path in sorted(root.glob("*.py"))
            if not path.name.startswith("_")
        ]
        return self.load_files(paths, config=config)

    def set_enabled(self, name: str, enabled: bool) -> bool:
        """启用或禁用一个插件，并持久化禁用集合。"""
        if enabled:
            if name in self._plugins:
                self._disabled.discard(name)
                self._persist_state()
                return True
            path = self._known_paths.get(name)
            if path is None:
                return False
            self._disabled.discard(name)
            success = self.load_files(
                [path], config=self._configs.get(name)
            ) == 1
            if not success:
                self._disabled.add(name)
            self._persist_state()
            return success
        if (
            name not in self._plugins
            and name not in self._known_paths
            and name not in self._disabled
        ):
            return False
        self._disabled.add(name)
        plugin = self._plugins.pop(name, None)
        if plugin is not None:
            self._deactivate(plugin)
        self._persist_state()
        return True

    def reload(self, name: str) -> bool:
        """关闭旧实例并重新导入同一路径；失败时插件保持未加载。"""
        plugin = self._plugins.get(name)
        if plugin is None:
            return False
        path = plugin.path
        self._deactivate(plugin)
        self._plugins.pop(name, None)
        return self.load_files(
            [path], config=self._configs.get(name)
        ) == 1

    def close(self) -> None:
        """逆序 teardown 并撤销每个插件的注册，不删除启停状态。"""
        for plugin in reversed(list(self._plugins.values())):
            self._deactivate(plugin)
        self._plugins.clear()

    def _make_api(self, kind: str) -> object | None:
        """按插件种类选择 API 工厂。"""
        if kind == "role":
            return (
                self._role_api_factory()
                if self._role_api_factory is not None
                else None
            )
        if kind == "interface":
            return (
                self._interface_api_factory()
                if self._interface_api_factory is not None
                else None
            )
        return self._api_factory()

    def _deactivate(self, plugin: LoadedPlugin) -> None:
        """执行 teardown 并关闭 API；异常隔离，不阻断后续插件。"""
        teardown = getattr(plugin.module, "teardown", None)
        if callable(teardown):
            try:
                teardown()
            except Exception:
                log.exception("插件 teardown 失败（已隔离）: %r", plugin.module)
        try:
            plugin.api.close()
        except Exception:
            log.exception("插件 API 关闭失败（已隔离）: %s", plugin.manifest.name)
        sys.modules.pop(plugin.module_name, None)

    def _manifest_for(
        self, path: Path, module: object
    ) -> PluginManifest | None:
        """读取并校验可选 manifest，失败时记录并跳过该插件。"""
        raw = getattr(module, "PLUGIN_MANIFEST", None)
        if raw is None:
            raw = {
                "name": getattr(module, "PLUGIN_NAME", path.stem),
                "version": getattr(module, "PLUGIN_VERSION", ""),
                "kind": getattr(module, "PLUGIN_KIND", "surface"),
                "requires_host": getattr(module, "PLUGIN_REQUIRES_HOST", ""),
                "requires_python": getattr(
                    module, "PLUGIN_REQUIRES_PYTHON", ""
                ),
            }
        if not isinstance(raw, dict):
            log.warning("插件 manifest 必须是字典（已跳过）: %s", path)
            return None
        try:
            name = str(
                raw.get("name")
                or getattr(module, "PLUGIN_NAME", path.stem)
            ).strip()
            kind = str(
                raw.get("kind")
                or getattr(module, "PLUGIN_KIND", "surface")
            ).strip()
            version = str(
                raw.get("version")
                or getattr(module, "PLUGIN_VERSION", "")
            ).strip()
            requires_host = str(
                raw.get("requires_host")
                or getattr(module, "PLUGIN_REQUIRES_HOST", "")
            ).strip()
            requires_python = str(
                raw.get("requires_python")
                or getattr(module, "PLUGIN_REQUIRES_PYTHON", "")
            ).strip()
        except Exception:
            log.exception("插件 manifest 字段非法（已跳过）: %s", path)
            return None
        if not name:
            log.warning("插件 manifest 缺少 name（已跳过）: %s", path)
            return None
        if kind not in _PLUGIN_KINDS:
            log.warning("未知插件类型 %r（已跳过）: %s", kind, path)
            return None
        return PluginManifest(
            name=name,
            version=version,
            kind=kind,
            requires_host=requires_host,
            requires_python=requires_python,
        )

    def _compatible(self, manifest: PluginManifest) -> bool:
        """检查宿主版本与 Python 版本的最小范围声明。"""
        host_version = _host_version()
        if not _satisfies(host_version, manifest.requires_host):
            log.warning(
                "插件 %s 需要宿主 %s，当前 %s（已跳过）",
                manifest.name,
                manifest.requires_host,
                host_version,
            )
            return False
        if not _satisfies(
            platform.python_version(), manifest.requires_python
        ):
            log.warning(
                "插件 %s 需要 Python %s，当前 %s（已跳过）",
                manifest.name,
                manifest.requires_python,
                platform.python_version(),
            )
            return False
        return True

    def _load_state(self) -> None:
        """从状态文件合并禁用集合；损坏时保留显式入参。"""
        if self._state_path is None:
            return
        try:
            data = read_json(self._state_path)
        except (OSError, ValueError):
            log.warning("插件状态文件损坏，忽略: %s", self._state_path)
            return
        if not isinstance(data, dict):
            return
        disabled = data.get("disabled")
        if isinstance(disabled, list):
            self._disabled.update(
                name for name in disabled if isinstance(name, str) and name
            )

    def _persist_state(self) -> None:
        """原子写入启停状态；失败只记录日志。"""
        if self._state_path is None:
            return
        try:
            atomic_write_json(
                self._state_path,
                {"disabled": sorted(self._disabled)},
            )
        except Exception:
            log.exception("插件状态写入失败: %s", self._state_path)


def _host_version() -> str:
    """读取本包版本；未安装时回退到开发版本。"""
    try:
        return importlib.metadata.version("npc-agent")
    except importlib.metadata.PackageNotFoundError:
        return "0.93.0"


def _version_tuple(value: str) -> tuple[int, ...]:
    """提取版本中的数字段，供最小范围比较。"""
    numbers = _VERSION_RE.findall(value)
    return tuple(int(part) for part in numbers) if numbers else ()


def _satisfies(actual: str, requirement: str) -> bool:
    """支持逗号分隔的 >=/<=/>/</== 最小版本约束。"""
    if not requirement:
        return True
    actual_tuple = _version_tuple(actual)
    for clause in requirement.split(","):
        clause = clause.strip()
        if not clause:
            continue
        match = re.match(r"^(>=|<=|==|>|<)?\s*(.+)$", clause)
        if match is None:
            return False
        operator = match.group(1) or ">="
        required = _version_tuple(match.group(2))
        if not required:
            return False
        if operator == ">=" and not actual_tuple >= required:
            return False
        if operator == "<=" and not actual_tuple <= required:
            return False
        if operator == ">" and not actual_tuple > required:
            return False
        if operator == "<" and not actual_tuple < required:
            return False
        if operator == "==" and not actual_tuple == required:
            return False
    return True


__all__ = ["LoadedPlugin", "PluginLoader", "PluginManifest"]
