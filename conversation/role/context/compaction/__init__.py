"""历史压缩包：定义与主流程、具体策略、结果适配与校验分开。"""

from .compact import (
    CompactedHistory,
    CompactionRequest,
    CompactionStrategy,
    ContextCompactionError,
    compact_history,
)
from .strategy import MAX_TURNS_OPTION, compact_characters, compact_turns
from .summarize import LLMSummaryCompactor
from .validation import validate_compaction_result

__all__ = [
    "CompactedHistory",
    "CompactionRequest",
    "CompactionStrategy",
    "ContextCompactionError",
    "LLMSummaryCompactor",
    "MAX_TURNS_OPTION",
    "compact_characters",
    "compact_history",
    "compact_turns",
    "validate_compaction_result",
]
