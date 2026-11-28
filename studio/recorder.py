"""Studio 的事件序列化与有限长度追踪记录器。"""

from __future__ import annotations

import copy
import time
from collections import deque
from dataclasses import asdict, is_dataclass
from enum import Enum
from typing import Any


def to_jsonable(value: Any) -> Any:
    """把框架事件中的 dataclass、元组与枚举转成 JSON 兼容值。"""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Enum):
        return to_jsonable(value.value)
    if is_dataclass(value):
        return to_jsonable(asdict(value))
    if isinstance(value, dict):
        return {str(key): to_jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset, deque)):
        return [to_jsonable(item) for item in value]
    return str(value)


class EventRecorder:
    """记录事件事实并提供按序号回溯的只读快照。"""

    def __init__(self, limit: int = 2000) -> None:
        """创建容量受限的记录器。"""
        if limit < 1:
            raise ValueError("事件记录容量必须大于 0")
        self._limit = limit
        self._sequence = 0
        self._events: deque[dict[str, Any]] = deque(maxlen=limit)

    def record(self, event: object) -> None:
        """追加一条事件并分配单调序号。"""
        self._sequence += 1
        self._events.append(
            {
                "sequence": self._sequence,
                "time": time.time(),
                "name": str(getattr(event, "name", type(event).__name__)),
                "type": type(event).__name__,
                "data": to_jsonable(event),
            }
        )

    def since(self, sequence: int) -> list[dict[str, Any]]:
        """返回指定序号后的独立事件副本，调用方修改不污染记录器。"""
        return copy.deepcopy(
            [event for event in self._events if event["sequence"] > sequence]
        )

    def snapshot(self) -> list[dict[str, Any]]:
        """返回完整可序列化事件快照，嵌套数据与内部缓冲隔离。"""
        return copy.deepcopy(list(self._events))

    @property
    def last_sequence(self) -> int:
        """返回最后分配的事件序号。"""
        return self._sequence
