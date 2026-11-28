"""上下文能力包：来源负责渲染，builder 负责排序组装与显式压缩相位。

当前 trigger 始终位于消息尾部且不可被压缩删除；未注入 compactor 时不做裁剪，
来源专属选项由各来源自己拥有。
"""

from conversation.role.types import ContextBuild

from .builder import ContextBuilder
from .compaction import (
    CompactionReport,
    CompactionRequest,
    CompactionResult,
    ContextCompactionError,
)
from .trigger import render_trigger

__all__ = [
    "CompactionReport",
    "CompactionRequest",
    "CompactionResult",
    "ContextBuild",
    "ContextBuilder",
    "ContextCompactionError",
    "render_trigger",
]
