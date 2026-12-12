"""Studio 项目工作区：项目目录、模板复制与项目清单。

一个项目目录包含 `project.json`、可选的 `records.sqlite3` 与 `run-state.json`。
工作区只负责文件与元数据，不启动会话；运行与编辑仍由 StudioRuntime 负责。
"""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from studio.project import (
    StudioProject,
    load_project,
    save_project,
)
from studio.templates import make_template


@dataclass(frozen=True)
class ProjectEntry:
    """工作区或内置示例中的一个项目摘要。"""

    id: str
    name: str
    mode: str
    profile: str
    description: str
    path: Path
    updated_at: float
    role_count: int = 0
    channel_count: int = 0
    fact_count: int = 0
    event_count: int = 0
    scene_count: int = 0
    story_count: int = 0
    provider_kind: str = ""
    provider_model: str = ""
    is_example: bool = False
    migrated: bool = False
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        """导出为 UI 可消费的项目摘要。"""
        return {
            "id": self.id,
            "name": self.name,
            "mode": self.mode,
            "profile": self.profile,
            "description": self.description,
            "path": str(self.path),
            "updated_at": self.updated_at,
            "role_count": self.role_count,
            "channel_count": self.channel_count,
            "fact_count": self.fact_count,
            "event_count": self.event_count,
            "scene_count": self.scene_count,
            "story_count": self.story_count,
            "provider_kind": self.provider_kind,
            "provider_model": self.provider_model,
            "is_example": self.is_example,
            "migrated": self.migrated,
            "error": self.error,
        }


class StudioWorkspace:
    """管理一个本地项目根目录与只读内置示例。"""

    def __init__(
        self,
        root: str | Path,
        *,
        examples_root: str | Path | None = None,
    ) -> None:
        """绑定工作区根目录；目录在首次创建项目时建立。"""
        self._root = Path(root).expanduser().resolve()
        self._examples_root = (
            Path(examples_root).expanduser().resolve()
            if examples_root is not None
            else Path(__file__).resolve().parent / "examples"
        )

    @property
    def root(self) -> Path:
        """返回工作区根目录。"""
        return self._root

    def ensure(self) -> Path:
        """创建工作区根目录并返回它。"""
        self._root.mkdir(parents=True, exist_ok=True)
        return self._root

    def list(self) -> list[ProjectEntry]:
        """扫描工作区中的项目目录，按更新时间倒序返回。"""
        if not self._root.is_dir():
            return []
        entries: list[ProjectEntry] = []
        for child in self._root.iterdir():
            if not child.is_dir():
                continue
            project_file = child / "project.json"
            if not project_file.is_file():
                continue
            entries.append(
                _entry(
                    project_file,
                    project_id=child.name,
                    is_example=False,
                )
            )
        entries.sort(key=lambda item: item.updated_at, reverse=True)
        return entries

    def examples(self) -> list[ProjectEntry]:
        """列出内置示例项目文件。"""
        if not self._examples_root.is_dir():
            return []
        entries = [
            _entry(
                path,
                project_id=path.stem,
                is_example=True,
            )
            for path in self._examples_root.glob("*.json")
        ]
        entries.sort(key=lambda item: item.name)
        return entries

    def preview_id(
        self,
        name: str,
        *,
        project_id: str = "",
        source_project_id: str = "",
    ) -> dict[str, Any]:
        """解析新建项目最终使用的目录 id，不创建任何文件。

        留空时返回按名称生成并经冲突消解后的目录名；显式 id 只做合法性
        与占用检查，不静默改名，保证对话框里看到的就是磁盘上的目录。
        `source_project_id` 用于复制项目时保持与 `duplicate` 相同的兜底规则。
        """
        requested = (project_id or "").strip()
        if requested:
            try:
                target_id = _safe_id(requested)
            except ValueError as exc:
                return {
                    "project_id": requested,
                    "available": False,
                    "message": str(exc),
                }
            exists = (self._root / target_id).exists()
            return {
                "project_id": target_id,
                "available": not exists,
                "message": "目录已存在，请换一个 ID" if exists else "",
            }
        base = _slugify(name or "")
        if source_project_id and _weak_slug(name or ""):
            base = f"{_safe_id(source_project_id)}-copy"
        target_id = _unique_id(base, self._root)
        return {
            "project_id": target_id,
            "available": True,
            "message": "",
        }

    def create(
        self,
        name: str,
        *,
        project_id: str = "",
        template: str = "blank",
        mode: str | None = None,
        profile: str | None = None,
    ) -> ProjectEntry:
        """按模板创建一个新项目目录并返回摘要。"""
        if not isinstance(name, str) or not name.strip():
            raise ValueError("项目名称不能为空")
        self.ensure()
        requested = project_id.strip() if project_id else ""
        target_id = (
            _safe_id(requested)
            if requested
            else _unique_id(_slugify(name), self._root)
        )
        target = self._root / target_id
        if target.exists():
            raise ValueError(f"项目目录已存在: {target_id}")
        data = make_template(template)
        data["name"] = name.strip()
        if mode is not None:
            data["mode"] = mode
        if profile is not None:
            data["profile"] = profile
        project = StudioProject.from_dict(data)
        target.mkdir(parents=True)
        save_project(project, target / "project.json")
        return _entry(target / "project.json", project_id=target_id)

    def copy_example(
        self,
        example_id: str,
        *,
        name: str = "",
        project_id: str = "",
    ) -> ProjectEntry:
        """把内置示例复制成工作区中的可编辑项目。"""
        source = self._examples_root / f"{_safe_id(example_id)}.json"
        if not source.is_file():
            raise ValueError(f"示例不存在: {example_id}")
        project = load_project(source, migrate_legacy=False)
        target_id = (
            _safe_id(project_id)
            if project_id
            else _unique_id(_slugify(name or project.name), self._root)
        )
        target = self._root / target_id
        if target.exists():
            raise ValueError(f"项目目录已存在: {target_id}")
        payload = project.to_dict()
        payload["name"] = (name.strip() or project.name)
        copied = StudioProject.from_dict(payload)
        target.mkdir(parents=True)
        save_project(copied, target / "project.json")
        return _entry(target / "project.json", project_id=target_id)

    def duplicate(
        self,
        project_id: str,
        *,
        name: str = "",
        new_project_id: str = "",
    ) -> ProjectEntry:
        """复制项目定义到新目录；运行记录与故事游标不复制。"""
        source = self.resolve(project_id)
        project = load_project(source / "project.json")
        target_name = name.strip() or f"{project.name} 副本"
        requested = new_project_id.strip()
        if requested:
            target_id = _safe_id(requested)
        else:
            base = _slugify(target_name)
            if _weak_slug(target_name):
                base = f"{_safe_id(project_id)}-copy"
            target_id = _unique_id(base, self._root)
        target = self._root / target_id
        if target.exists():
            raise ValueError(f"项目目录已存在: {target_id}")
        payload = project.to_dict()
        payload["name"] = target_name
        copied = StudioProject.from_dict(payload)
        target.mkdir(parents=True)
        save_project(copied, target / "project.json")
        return _entry(target / "project.json", project_id=target_id)

    def delete(self, project_id: str) -> None:
        """删除工作区中的一个项目目录及其运行记录。"""
        target = self.resolve(project_id)
        if target.parent != self._root:
            raise ValueError(f"非法项目路径: {project_id}")
        shutil.rmtree(target)

    def resolve(self, project_id: str) -> Path:
        """把项目 id 解析为工作区内的项目目录。"""
        safe = _safe_id(project_id)
        target = (self._root / safe).resolve()
        if target.parent != self._root:
            raise ValueError(f"非法项目路径: {project_id}")
        if not (target / "project.json").is_file():
            raise ValueError(f"项目不存在: {project_id}")
        return target

    def entry(self, project_id: str) -> ProjectEntry:
        """返回工作区中一个项目的摘要。"""
        target = self.resolve(project_id)
        return _entry(target / "project.json", project_id=project_id)


def _entry(
    project_file: Path,
    *,
    project_id: str,
    is_example: bool = False,
) -> ProjectEntry:
    """读取项目文件元数据；失败时保留错误信息。"""
    updated_at = 0.0
    try:
        updated_at = project_file.stat().st_mtime
    except OSError:
        pass
    try:
        project = load_project(
            project_file, migrate_legacy=not is_example
        )
        try:
            updated_at = project_file.stat().st_mtime
        except OSError:
            pass
        backup = project_file.with_name(project_file.name + ".bak")
        return ProjectEntry(
            id=project_id,
            name=project.name,
            mode=project.mode,
            profile=project.profile,
            description=project.description,
            path=project_file,
            updated_at=updated_at,
            role_count=len(project.roles),
            channel_count=len(project.channels),
            fact_count=len(project.facts),
            event_count=len(project.events),
            scene_count=len(project.scenes),
            story_count=len(project.story_tree.nodes),
            provider_kind=project.provider.kind,
            provider_model=project.provider.model,
            is_example=is_example,
            migrated=backup.is_file(),
        )
    except (OSError, ValueError) as exc:
        return ProjectEntry(
            id=project_id,
            name=project_id,
            mode="",
            profile="",
            description="",
            path=project_file,
            updated_at=updated_at,
            is_example=is_example,
            error=str(exc),
        )


def _ascii_slug(name: str) -> str:
    """提取名称中的 ASCII 小写片段。"""
    lowered = name.strip().lower()
    return re.sub(r"[^a-z0-9]+", "-", lowered).strip("-")


def _weak_slug(name: str) -> bool:
    """判断名称是否不足以形成可读目录。"""
    return len(_ascii_slug(name).replace("-", "")) < 3


def _slugify(name: str) -> str:
    """把项目名称转成稳定的 ASCII 目录名。

    CJK 名称经常只留下单字母或 `id` 这类偶然的 ASCII 片段；少于三个有效
    字符时用创建日期兜底，由 `_unique_id` 补足冲突序号，避免生成
    与项目名无关的目录。
    """
    slug = _ascii_slug(name)
    if _weak_slug(name):
        return f"project-{date.today().strftime('%Y%m%d')}"
    return slug


def _unique_id(base: str, root: Path) -> str:
    """生成工作区内不冲突的项目 id。"""
    candidate = base
    index = 2
    while (root / candidate).exists():
        candidate = f"{base}-{index}"
        index += 1
    return candidate


def _safe_id(value: str) -> str:
    """拒绝会把项目 id 变成非法路径的值。"""
    invalid = set('<>:"/\\|?*')
    if (
        not value
        or value in {".", ".."}
        or any(char in invalid or ord(char) < 32 for char in value)
    ):
        raise ValueError(f"非法项目 id: {value!r}")
    return value


__all__ = ["ProjectEntry", "StudioWorkspace"]
