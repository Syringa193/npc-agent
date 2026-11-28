"""事件日志：把类型化事件写成 JSONL，供 demo/场景调试与成本分析。

JsonlEventLog.attach(events) 订阅全部 TURN_EVENTS，每行一个事件；
payload 包含上下文块 hash/字数、provider usage、阶段耗时等。
只订阅只读事件流，不参与框架机制。
"""

import json
from dataclasses import fields, is_dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from conversation.event_stream import EventStream
from conversation.turn_events import TURN_EVENTS


def to_jsonable(value: Any) -> Any:
    """把事件载荷转成 json 可写的结构（dataclass / Enum / tuple / dict）。"""
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: to_jsonable(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {str(k): to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_jsonable(v) for v in value]
    return value


class JsonlEventLog:
    """把回合事件逐行追加到 JSONL。游戏侧可换成数据库/遥测管道。"""

    def __init__(self, path: str | Path) -> None:
        """确保日志文件父目录存在。"""
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)

    def attach(self, events: EventStream) -> None:
        """订阅全部回合事件并逐行追加到文件。"""
        for event_cls in TURN_EVENTS:
            events.on_event(event_cls, self._handle)

    async def _handle(self, event: Any) -> None:
        """把一条事件序列化为 JSONL 记录。"""
        record = {"event": event.name, "payload": to_jsonable(event)}
        with self._path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
