"""最小插件加载器：文件/目录扫描、两阶段激活、失败隔离与 teardown。

约定：插件模块暴露 `setup(api)`，可选 `teardown()`，并用 PLUGIN_KIND 声明
所属层（默认 "surface"）。三层各归其主，加载器按 kind 路由到对应 API：
- "interface"：接口层（Pipeline 管）→ InterfaceAPI（边界闸门 + 事件）；
- "surface"：表层（对话层 runtime 管）→ PluginAPI（节点/边/调度/能力）；
- "role"：角色钩子（role 域管）→ RoleHookAPI（agent 循环内部钩子）。

第一阶段只导入模块；第二阶段按输入顺序依次 setup（load_directory 先按文件名
排序）；单个失败只跳过该插件。每个插件独占一个 api，其注册被记录；close() 逆序
teardown 并撤销注册。热重载、依赖声明和沙箱暂不做：当前是 demo 级加载器。
"""

from __future__ import annotations

import importlib.util
import logging
import sys
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from conversation.plugins.api import PluginAPI
from conversation.role.hooks.api import RoleHookAPI
from interfaces.api import InterfaceAPI

log = logging.getLogger(__name__)


class PluginLoader:
    """最小插件加载器：两阶段导入/激活、失败隔离与逆序 teardown。

    先导入全部模块，再按输入顺序 setup，避免 setup 期间触发后续模块导入；
    UUID 模块名支持 dataclass 等 sys.modules 反射。每个插件独占 API，setup 失败
    立即关闭该 API。close 只停用与撤销注册，不卸载 sys.modules，也不提供热重载。
    """

    def __init__(
        self,
        *,
        api_factory: Callable[[], PluginAPI],
        role_api_factory: Callable[[], RoleHookAPI] | None = None,
        interface_api_factory: Callable[[], InterfaceAPI] | None = None,
    ) -> None:
        """保存三层 API 工厂并初始化已加载模块账本。"""
        self._api_factory = api_factory
        self._role_api_factory = role_api_factory
        self._interface_api_factory = interface_api_factory
        self._modules: list[tuple[object, object]] = []

    def load_file(
        self, path: str | Path, *, config: Any | None = None
    ) -> bool:
        """加载单个插件文件，返回是否成功。"""
        return self.load_files([path], config=config) == 1

    def load_files(
        self, paths: list[str | Path], *, config: Any | None = None
    ) -> int:
        """导入并激活一批插件，返回成功数量。

        导入失败或缺少 setup 的模块不进入第二阶段；setup 失败只关闭该插件独立
        API，不影响已加载插件。模块执行前先注册 sys.modules，失败时清理残片。
        """
        staged: list[tuple[Path, str, object]] = []
        for raw in paths:
            path = Path(raw)
            module_name = f"npc_plugin_{path.stem}_{uuid.uuid4().hex}"
            try:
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
            if not callable(getattr(module, "setup", None)):
                sys.modules.pop(module_name, None)
                log.warning("插件没有 setup(api)，已跳过: %s", path)
                continue
            staged.append((path, module_name, module))

        loaded = 0
        for path, module_name, module in staged:
            kind = getattr(module, "PLUGIN_KIND", "surface")
            if kind == "role":
                if self._role_api_factory is None:
                    sys.modules.pop(module_name, None)
                    log.warning("角色钩子插件没有 role_api_factory，已跳过: %s", path)
                    continue
                api = self._role_api_factory()
            elif kind == "interface":
                if self._interface_api_factory is None:
                    sys.modules.pop(module_name, None)
                    log.warning("接口插件没有 interface_api_factory，已跳过: %s", path)
                    continue
                api = self._interface_api_factory()
            elif kind == "surface":
                api = self._api_factory()
            else:
                sys.modules.pop(module_name, None)
                log.warning("未知插件类型 %r，已跳过: %s", kind, path)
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
            self._modules.append((module, api))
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

    @property
    def loaded_count(self) -> int:
        """已成功加载的插件数量。"""
        return len(self._modules)

    def close(self) -> None:
        """逆序执行 teardown 并撤销每个插件的注册。

        teardown 异常隔离后仍关闭对应 API；这里的“卸载”只停止插件行为，不删除
        sys.modules 或回滚模块导入产生的进程级副作用。
        """
        for module, api in reversed(self._modules):
            teardown = getattr(module, "teardown", None)
            if callable(teardown):
                try:
                    teardown()
                except Exception:
                    log.exception("插件 teardown 失败（已隔离）: %r", module)
            api.close()
        self._modules.clear()
