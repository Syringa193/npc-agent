"""技能目录：扫描显式根目录，解析 SKILL.md 元数据并按需读取正文。

技能是宿主内容能力，不进入核心；目录只负责文件发现、frontmatter 最小解析与
路径边界。正文不常驻上下文，只有激活后的 SkillRuntime 才会让 contributor 读取。
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

_NAME_PATTERN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


@dataclass(frozen=True)
class SkillMeta:
    """一个已发现技能的索引元数据；正文按需从 path 读取。"""

    name: str
    description: str
    path: Path
    allowed_tools: tuple[str, ...] | None = None
    disable_model_invocation: bool = False


class SkillCatalog:
    """显式技能根目录的只读目录；同名技能先发现者胜。"""

    def __init__(
        self,
        roots: Iterable[str | Path],
        *,
        max_body_bytes: int = 128 * 1024,
        max_description_chars: int = 1024,
    ) -> None:
        """校验根目录并立即扫描；目录错误在装配期失败。"""
        if isinstance(roots, (str, Path)):
            roots = (roots,)
        raw_roots = [Path(root).expanduser().resolve() for root in roots]
        if not raw_roots:
            raise ValueError("至少需要一个技能根目录")
        for root in raw_roots:
            if not root.is_dir():
                raise ValueError(f"技能根目录不存在: {root}")
        self._roots = tuple(raw_roots)
        self._max_body_bytes = max(1, int(max_body_bytes))
        self._max_description_chars = max(1, int(max_description_chars))
        self._skills: dict[str, SkillMeta] = {}
        self._bodies: dict[str, str] = {}
        self.reload()

    @property
    def roots(self) -> tuple[Path, ...]:
        """返回已解析的技能根目录。"""
        return self._roots

    def reload(self) -> None:
        """重新扫描全部根目录；同名技能保留第一次发现的结果。"""
        self._skills.clear()
        self._bodies.clear()
        for root in self._roots:
            try:
                paths = sorted(root.rglob("SKILL.md"))
            except OSError:
                log.warning("技能目录扫描失败: %s", root, exc_info=True)
                continue
            for path in paths:
                if path.is_file():
                    self._load_skill(path, root)

    def names(self) -> tuple[str, ...]:
        """返回排序后的技能名。"""
        return tuple(sorted(self._skills))

    def get(self, name: str) -> SkillMeta | None:
        """按名读取技能元数据；不存在时返回 None。"""
        return self._skills.get(name)

    def metadata(
        self, names: Iterable[str] | None = None
    ) -> tuple[SkillMeta, ...]:
        """按名称筛选并排序返回元数据。"""
        selected = (
            set(self._skills)
            if names is None
            else {name for name in names if name in self._skills}
        )
        return tuple(self._skills[name] for name in sorted(selected))

    def body(self, name: str) -> str:
        """返回技能正文；未发现时抛出 KeyError。"""
        try:
            return self._bodies[name]
        except KeyError as exc:
            raise KeyError(f"未知技能: {name}") from exc

    def _load_skill(self, path: Path, root: Path) -> None:
        """校验路径并解析单个 SKILL.md。"""
        try:
            resolved = path.resolve()
        except OSError:
            log.warning("技能路径不可解析: %s", path)
            return
        if not resolved.is_relative_to(root):
            log.warning("技能路径越出根目录，已忽略: %s", path)
            return
        try:
            raw = resolved.read_bytes()
        except OSError:
            log.warning("技能文件不可读: %s", path, exc_info=True)
            return
        if len(raw) > self._max_body_bytes:
            log.warning("技能文件超过大小上限，已忽略: %s", path)
            return
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            log.warning("技能文件不是 UTF-8，已忽略: %s", path)
            return
        metadata, body = parse_frontmatter(text)
        name = str(metadata.get("name") or resolved.parent.name).strip()
        if not _valid_name(name):
            log.warning("技能名不合法，已忽略: %s", name)
            return
        description = str(metadata.get("description") or "").strip()
        if not description:
            log.warning("技能缺少 description，已忽略: %s", path)
            return
        body = body.strip("\n")
        if not body.strip():
            log.warning("技能正文为空，已忽略: %s", path)
            return
        if name in self._skills:
            log.warning("技能重名，已忽略后发现的定义: %s", name)
            return
        allowed_tools = _as_list(
            metadata.get("allowed-tools", metadata.get("allowed_tools"))
        )
        disabled = _as_bool(
            metadata.get(
                "disable-model-invocation",
                metadata.get("disable_model_invocation", False),
            )
        )
        self._skills[name] = SkillMeta(
            name=name,
            description=description[: self._max_description_chars],
            path=resolved,
            allowed_tools=allowed_tools,
            disable_model_invocation=disabled,
        )
        self._bodies[name] = body


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """解析 SKILL.md 的简单 YAML frontmatter；不支持完整 YAML。

    支持标量、引号、行内列表与缩进列表；未知字段原样保留但不解释。没有闭合
    分隔符时按无 frontmatter 处理，正文保持原文本。
    """
    normalized = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if not lines or lines[0].strip() != "---":
        return {}, normalized
    closing = None
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            closing = index
            break
    if closing is None:
        return {}, normalized
    metadata = _parse_frontmatter_lines(lines[1:closing])
    body = "\n".join(lines[closing + 1 :]).lstrip("\n")
    return metadata, body


def _parse_frontmatter_lines(lines: list[str]) -> dict[str, Any]:
    """解析 frontmatter 行，支持键值、行内列表与缩进列表。"""
    metadata: dict[str, Any] = {}
    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            index += 1
            continue
        if ":" not in line:
            index += 1
            continue
        key, raw_value = line.split(":", 1)
        key = key.strip()
        value = raw_value.strip()
        if value:
            metadata[key] = _scalar(value)
            index += 1
            continue
        items: list[str] = []
        cursor = index + 1
        while cursor < len(lines):
            item_line = lines[cursor]
            item = item_line.strip()
            if item.startswith("- "):
                items.append(_strip_quotes(item[2:].strip()))
                cursor += 1
                continue
            if not item or item.startswith("#"):
                cursor += 1
                continue
            break
        metadata[key] = items if items else ""
        index = cursor
    return metadata


def _scalar(value: str) -> Any:
    """把标量或行内列表转换成字符串/列表。"""
    if value.startswith("[") and value.endswith("]"):
        inner = value[1:-1].strip()
        if not inner:
            return []
        return [
            _strip_quotes(item.strip())
            for item in inner.split(",")
            if item.strip()
        ]
    return _strip_quotes(value)


def _strip_quotes(value: str) -> str:
    """去掉成对的单引号或双引号。"""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        return value[1:-1]
    return value


def _as_list(value: Any) -> tuple[str, ...] | None:
    """把 allowed-tools 字段收敛为元组；缺省返回 None。"""
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        return tuple(str(item).strip() for item in value if str(item).strip())
    text = str(value).strip()
    if not text:
        return ()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    return tuple(
        item.strip() for item in text.split(",") if item.strip()
    )


def _as_bool(value: Any) -> bool:
    """把常见布尔字符串转换为布尔值。"""
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _valid_name(name: str) -> bool:
    """技能名必须是 1-64 位小写字母/数字/连字符。"""
    return 1 <= len(name) <= 64 and _NAME_PATTERN.fullmatch(name) is not None


__all__ = ["SkillCatalog", "SkillMeta", "parse_frontmatter"]
