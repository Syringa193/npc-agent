"""文本规则与宏替换：纯函数，不依赖运行时或持久化。

规则按 placement 分组、按声明顺序应用；宏在规则之前展开。未知宏保持原样，
避免宿主拼写错误时把提示词内容吞掉。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

PLACEMENTS = frozenset({"input", "output", "prompt"})
_MACRO_RE = re.compile(r"\{\{\s*([A-Za-z0-9_.-]+)\s*\}\}")


@dataclass(frozen=True)
class TextRule:
    """一条按 placement 生效的正则替换规则。"""

    name: str
    pattern: str
    replacement: str = ""
    placement: str = "output"
    ignore_case: bool = False
    depth: int | None = None
    enabled: bool = True

    def __post_init__(self) -> None:
        """校验 placement 与 depth，非法值按安全默认收敛。"""
        placement = str(self.placement or "output").lower()
        object.__setattr__(
            self,
            "placement",
            placement if placement in PLACEMENTS else "output",
        )
        if self.depth is not None:
            object.__setattr__(self, "depth", max(0, int(self.depth)))

    def apply(self, text: str) -> str:
        """对单条文本执行一次替换；非法正则原样返回。"""
        if not self.enabled or not self.pattern:
            return text
        flags = re.IGNORECASE if self.ignore_case else 0
        try:
            return re.sub(self.pattern, self.replacement, text, flags=flags)
        except re.error:
            return text


@dataclass(frozen=True)
class TextRules:
    """一组规则与宏表；规则按声明顺序稳定执行。"""

    rules: tuple[TextRule, ...] = ()
    macros: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """收敛规则为元组并复制宏表。"""
        object.__setattr__(self, "rules", tuple(self.rules))
        object.__setattr__(self, "macros", dict(self.macros))

    def expand(self, text: str) -> str:
        """展开已知 {{name}} 宏；未知宏保持原样。"""
        if not self.macros:
            return text

        def replace(match: re.Match[str]) -> str:
            """返回宏值；未声明时保留原片段。"""
            key = match.group(1)
            return str(self.macros[key]) if key in self.macros else match.group(0)

        return _MACRO_RE.sub(replace, text)

    def apply(self, text: str, placement: str) -> str:
        """展开宏后按 placement 顺序应用全部匹配规则。"""
        result = self.expand(text)
        for rule in self.rules:
            if rule.placement == placement:
                result = rule.apply(result)
        return result

    def apply_messages(self, messages, placement: str):
        """按消息列表应用规则；prompt 规则可声明尾部 depth 窗口。"""
        result = list(messages)
        for index, message in enumerate(result):
            result[index] = type(message)(
                message.role,
                self.expand(message.content),
                message.tool_calls,
                message.tool_call_id,
            )
        for rule in self.rules:
            if rule.placement != placement or not rule.enabled:
                continue
            start = (
                max(0, len(result) - rule.depth)
                if rule.depth is not None
                else 0
            )
            for index in range(start, len(result)):
                message = result[index]
                result[index] = type(message)(
                    message.role,
                    rule.apply(message.content),
                    message.tool_calls,
                    message.tool_call_id,
                )
        return result


__all__ = ["PLACEMENTS", "TextRule", "TextRules"]
