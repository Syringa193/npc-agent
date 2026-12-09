"""提示词模板：文件名即命令，只做参数展开，不进入模型回合。

模板能力属于宿主输入侧；展开后的文本仍走正常提交与激活流程，核心不解释
模板语法，也不把模板当作技能正文。
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .catalog import parse_frontmatter

_TEMPLATE_TOKEN = re.compile(
    r"\$\{(?P<default_index>\d+):-(?P<default_value>[^}]*)\}"
    r"|\$\{@:-(?P<default_rest>[^}]*)\}"
    r"|\$\{@:(?P<slice_start>\d+):(?P<slice_length>\d+)\}"
    r"|\$\{@:(?P<rest_start>\d+)\}"
    r"|\$(?P<all>@|ARGUMENTS)(?![A-Za-z0-9_])"
    r"|\$(?P<index>\d+)"
)


@dataclass(frozen=True)
class PromptTemplate:
    """一个可展开的 Markdown 提示词模板。"""

    name: str
    description: str
    argument_hint: str
    body: str
    path: Path


class TemplateCatalog:
    """扫描一个目录下的 Markdown 模板，提供命令式展开。"""

    def __init__(
        self, root: str | Path, *, max_template_bytes: int = 256 * 1024
    ) -> None:
        """解析模板目录并立即扫描其中的 .md 直接子文件。"""
        self._root = Path(root).expanduser().resolve()
        if not self._root.is_dir():
            raise ValueError(f"模板目录不存在: {self._root}")
        self._max_template_bytes = max(1, int(max_template_bytes))
        self._templates: dict[str, PromptTemplate] = {}
        self.reload()

    @property
    def root(self) -> Path:
        """返回已解析的模板目录。"""
        return self._root

    def reload(self) -> None:
        """重新扫描模板文件；同名文件先扫描者胜。"""
        self._templates.clear()
        for path in sorted(self._root.glob("*.md")):
            if not path.is_file():
                continue
            template = self._load(path)
            if template is None:
                continue
            if template.name in self._templates:
                continue
            self._templates[template.name] = template

    def names(self) -> tuple[str, ...]:
        """返回排序后的模板命令名。"""
        return tuple(sorted(self._templates))

    def get(self, name: str) -> PromptTemplate | None:
        """按命令名读取模板。"""
        return self._templates.get(name)

    def render(self, name: str, arguments: str = "") -> str:
        """展开指定模板；参数按 shell 风格切分。"""
        template = self._templates.get(name)
        if template is None:
            raise KeyError(f"未知模板: {name}")
        args = shlex.split(arguments) if arguments.strip() else []
        return expand_template(template.body, args)

    def _load(self, path: Path) -> PromptTemplate | None:
        """校验路径与大小后读取并解析单个模板文件。"""
        try:
            resolved = path.resolve()
            if not resolved.is_relative_to(self._root):
                return None
            raw = resolved.read_bytes()
        except OSError:
            return None
        if len(raw) > self._max_template_bytes:
            return None
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
        metadata, body = parse_frontmatter(text)
        body = body.strip()
        if not body:
            return None
        description = str(metadata.get("description") or "").strip()
        if not description:
            description = next(
                (line.strip() for line in body.splitlines() if line.strip()),
                path.stem,
            )
        return PromptTemplate(
            name=path.stem,
            description=description,
            argument_hint=str(metadata.get("argument-hint") or "").strip(),
            body=body,
            path=resolved,
        )


def expand_template(text: str, args: Sequence[str]) -> str:
    """展开 `$1`、`$@`、默认值与切片语法；缺失位置参数为空。

    只扫描原始模板一次，参数值中出现的 `$1`/`$@` 等文本不会被再次展开。
    """
    values = list(args)

    def replace(match: re.Match[str]) -> str:
        """按命中的占位符类型返回一次替换结果。"""
        default_index = match.group("default_index")
        if default_index is not None:
            index = int(default_index)
            if 1 <= index <= len(values) and values[index - 1]:
                return values[index - 1]
            return match.group("default_value") or ""
        default_rest = match.group("default_rest")
        if default_rest is not None:
            return " ".join(values) if values else (default_rest or "")
        slice_start = match.group("slice_start")
        if slice_start is not None:
            start = max(1, int(slice_start))
            length = max(0, int(match.group("slice_length")))
            return " ".join(values[start - 1 : start - 1 + length])
        rest_start = match.group("rest_start")
        if rest_start is not None:
            start = max(1, int(rest_start))
            return " ".join(values[start - 1 :])
        if match.group("all") is not None:
            return " ".join(values)
        index = int(match.group("index"))
        return values[index - 1] if 1 <= index <= len(values) else ""

    return _TEMPLATE_TOKEN.sub(replace, text)


__all__ = [
    "PromptTemplate",
    "TemplateCatalog",
    "expand_template",
]
