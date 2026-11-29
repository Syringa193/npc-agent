"""上下文能力包：合同按需导出，默认实现不在导入包时加载。

来源负责渲染，builder 负责排序组装与显式压缩相位。当前 trigger 始终位于消息
尾部且不可被压缩删除；未注入 compactor 时不做裁剪。
"""

from conversation.role.types import ContextBuild

__all__ = [
    "CompactionReport",
    "CompactionRequest",
    "CompactionResult",
    "ContextBuild",
    "ContextBuilder",
    "ContextCompactionError",
    "render_trigger",
]


def __getattr__(name: str):
    """按需加载默认实现，避免合同导入拖入 builder 或具体策略。"""
    if name == "ContextBuilder":
        from .builder import ContextBuilder

        return ContextBuilder
    if name == "render_trigger":
        from .trigger import render_trigger

        return render_trigger
    if name in {
        "CompactionReport",
        "CompactionRequest",
        "CompactionResult",
        "ContextCompactionError",
    }:
        from .compaction import (
            CompactionReport,
            CompactionRequest,
            CompactionResult,
            ContextCompactionError,
        )

        return {
            "CompactionReport": CompactionReport,
            "CompactionRequest": CompactionRequest,
            "CompactionResult": CompactionResult,
            "ContextCompactionError": ContextCompactionError,
        }[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
