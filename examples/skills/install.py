"""技能装配入口：创建并安装 SkillPlugin，返回可关闭句柄。"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from .plugin import SkillHost, SkillPlugin


def install_skills(
    host: SkillHost,
    roots: Iterable[str | Path],
    *,
    roles: Mapping[str, Iterable[str] | None] | None = None,
    **options: Any,
) -> SkillPlugin:
    """创建一个技能插件并立即安装；返回可关闭实例。"""
    return SkillPlugin(host, roots, roles=roles, **options).install()


__all__ = ["install_skills"]
