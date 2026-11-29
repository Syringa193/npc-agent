"""压缩能力合同：请求、结果、观测回执与不变量校验。

这些类型只属于可替换压缩模块；共享的 ContextBlock / ContextBuild 仍在
role/types.py。策略的 options 与 report.data 是开放袋，字段语义由策略解释。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from conversation.role.types import ContextBuild, RoleError


@dataclass(frozen=True)
class CompactionReport:
    """一次压缩策略的可观测结果。"""

    applied: bool
    strategy: str
    before_chars: int
    after_chars: int
    dropped_blocks: int = 0
    dropped_messages: int = 0
    summary: str = ""
    # 策略自定义观测指标；核心不解释
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CompactionRequest:
    """交给具体压缩策略的完整输入；模块内策略解释选项。"""

    role_id: str
    turn_id: str
    build: ContextBuild
    history_count: int
    max_prompt_chars: int | None
    options: dict[str, Any]


@dataclass(frozen=True)
class CompactionResult:
    """压缩策略产物；builder 负责校验 trigger 与预算不变量。"""

    build: ContextBuild
    report: CompactionReport


class ContextCompactionError(RoleError, RuntimeError):
    """压缩策略违反上下文不变量或无法满足声明预算。"""


def validate_compaction_result(
    request: CompactionRequest,
    result: CompactionResult,
    *,
    max_prompt_chars: int | None = None,
) -> ContextBuild:
    """校验压缩结果并返回 ContextBuild，报告仍保留在结果对象中。

    trigger 内容与尾部位置不可改变；开放 data 必须保留。实际消息字数必须满足
    声明预算，报告的前后字数必须与真实结果一致，未触发的策略不能改动构建。
    """
    if not isinstance(result, CompactionResult):
        raise ContextCompactionError("compactor 必须返回 CompactionResult")
    if not isinstance(result.build, ContextBuild):
        raise ContextCompactionError("compaction 结果缺少 ContextBuild")
    if not isinstance(result.report, CompactionReport):
        raise ContextCompactionError("compaction 结果缺少 CompactionReport")
    if result.build.trigger != request.build.trigger:
        raise ContextCompactionError("compaction 不得改写当前 trigger")
    if result.build.data != request.build.data:
        raise ContextCompactionError("compaction 不得改写开放 data")
    if request.build.trigger and tuple(
        result.build.messages[-len(request.build.trigger) :]
    ) != request.build.trigger:
        raise ContextCompactionError("compaction 必须保留尾部 trigger")
    before = sum(len(message.content) for message in request.build.messages)
    total = sum(len(message.content) for message in result.build.messages)
    if result.report.before_chars != before:
        raise ContextCompactionError("compaction 报告原始字数与实际结果不一致")
    if result.report.after_chars != total:
        raise ContextCompactionError("compaction 报告字数与实际结果不一致")
    if max_prompt_chars is not None and total > max_prompt_chars:
        raise ContextCompactionError(
            f"compaction 后仍有 {total} 字符，超过预算 {max_prompt_chars}"
        )
    if result.report.dropped_blocks < 0 or result.report.dropped_messages < 0:
        raise ContextCompactionError("compaction 丢弃数量不能为负数")
    if not result.report.applied and (
        result.build.blocks != request.build.blocks
        or result.build.data != request.build.data
    ):
        raise ContextCompactionError("未触发的 compaction 不得修改构建")
    return result.build


__all__ = [
    "CompactionReport",
    "CompactionRequest",
    "CompactionResult",
    "ContextCompactionError",
    "validate_compaction_result",
]
