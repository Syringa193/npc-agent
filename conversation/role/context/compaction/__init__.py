"""上下文压缩能力：请求/结果合同、不变量校验与可替换策略。

压缩默认关闭；策略只能改写历史块，必须原样保留尾部 trigger 与开放 data，
最终预算和报告字数由统一校验器裁决。
"""

from .characters import compact_characters
from .turns import MAX_TURNS_OPTION, compact_turns
from .types import (
    CompactionReport,
    CompactionRequest,
    CompactionResult,
    ContextCompactionError,
    validate_compaction_result,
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
