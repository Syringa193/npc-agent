"""上下文压缩能力：合同直接导出，策略与校验器按需加载。

压缩默认关闭；策略只能改写历史块，必须原样保留尾部 trigger 与开放 data，
最终预算和报告字数由统一校验器裁决。
"""

from .types import (
    CompactionReport,
    CompactionRequest,
    CompactionResult,
    ContextCompactionError,
)

__all__ = [
    "MAX_TURNS_OPTION",
    "CompactionReport",
    "CompactionRequest",
    "CompactionResult",
    "ContextCompactionError",
    "compact_characters",
    "compact_turns",
    "validate_compaction_result",
]


def __getattr__(name: str):
    """按需加载具体压缩策略，保持 DTO 导入为纯合同路径。"""
    if name == "compact_characters":
        from .characters import compact_characters

        return compact_characters
    if name == "compact_turns":
        from .turns import compact_turns

        return compact_turns
    if name == "MAX_TURNS_OPTION":
        from .turns import MAX_TURNS_OPTION

        return MAX_TURNS_OPTION
    if name == "validate_compaction_result":
        from .types import validate_compaction_result

        return validate_compaction_result
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
