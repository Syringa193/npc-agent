"""工具输出预算：按 UTF-8 字节与行数裁剪只读结果，避免挤爆上下文。

这是角色 agent 循环的默认钩子能力（on_after_tool_call），不是表层插件：
工具在 role agent 里执行与回填，输出限额也在这里注册。保留头部适合文件/
结构化开头，保留尾部适合日志与命令结果。未超限时不改变 content 类型；超限
后替换为带明确标记的文本，不改变工具调用本身或游戏状态。
"""

from __future__ import annotations

import json
from dataclasses import replace

from conversation.role.hooks.api import RoleHookAPI
from conversation.role.types import RoleHookContext, ToolExchange


def truncate_tool_text(
    text: str,
    *,
    max_bytes: int = 8192,
    max_lines: int = 200,
    retain: str = "tail",
) -> tuple[str, bool]:
    """按 UTF-8 字节与行数双预算裁剪文本，并返回是否截断。

    截断标记本身也占预算；head 适合结构化开头，tail 适合日志。单行超限时按
    UTF-8 边界截取，未超限则保留原 content 类型。
    """
    if retain not in {"head", "tail"}:
        raise ValueError("retain 必须是 head 或 tail")
    max_bytes = max(1, max_bytes)
    max_lines = max(1, max_lines)
    raw = text.encode("utf-8")
    lines = text.splitlines(keepends=True)
    if len(raw) <= max_bytes and len(lines) <= max_lines:
        return text, False

    label = "头部" if retain == "head" else "尾部"
    marker = f"...[截断：原 {len(raw)} 字节/{len(lines)} 行，保留{label}]"
    marker = _utf8_edge(marker, max_bytes, "head")
    marker_bytes = len(marker.encode("utf-8"))
    content_budget = max(0, max_bytes - marker_bytes - 1)
    line_budget = max(0, max_lines - 1)

    selected: list[str] = []
    used = 0
    candidates = lines if retain == "head" else list(reversed(lines))
    for line in candidates:
        size = len(line.encode("utf-8"))
        if len(selected) >= line_budget or used + size > content_budget:
            break
        selected.append(line)
        used += size
    if not selected and lines and line_budget and content_budget:
        partial = _utf8_edge(
            lines[0] if retain == "head" else lines[-1],
            content_budget,
            retain,
        )
        selected.append(partial)
    if retain == "tail":
        selected.reverse()
    separator = "\n" if selected else ""
    return "".join(selected) + separator + marker, True


def _utf8_edge(text: str, max_bytes: int, retain: str) -> str:
    """在单行超限时按 UTF-8 边界截取头部或尾部。"""
    raw = text.encode("utf-8")[:max_bytes]
    if retain == "tail":
        raw = text.encode("utf-8")[-max_bytes:]
    return raw.decode("utf-8", errors="ignore")


def install_tool_limits(
    api: RoleHookAPI,
    *,
    max_bytes: int = 8192,
    max_lines: int = 200,
    retain: str = "tail",
) -> None:
    """注册默认工具输出裁剪钩子。"""
    if retain not in {"head", "tail"}:
        raise ValueError("retain 必须是 head 或 tail")

    def limit(context: RoleHookContext, exchange: ToolExchange) -> ToolExchange:
        """使用本次安装参数裁剪一个工具结果。"""
        result = exchange.result
        if not result.ok or result.content is None:
            return exchange
        if isinstance(result.content, str):
            text = result.content
        else:
            try:
                text = json.dumps(
                    result.content,
                    ensure_ascii=False,
                    sort_keys=True,
                    default=str,
                )
            except (TypeError, ValueError):
                text = str(result.content)
        limited, truncated = truncate_tool_text(
            text,
            max_bytes=max_bytes,
            max_lines=max_lines,
            retain=retain,
        )
        if not truncated:
            return exchange
        return replace(exchange, result=replace(result, content=limited))

    api.on_after_tool_call(limit)


__all__ = ["install_tool_limits", "truncate_tool_text"]