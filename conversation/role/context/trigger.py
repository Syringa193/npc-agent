"""把本次回合的开放触发载荷渲染为上下文尾部消息。

REPLY 使用 user 消息；REACT/INITIATE 使用带沉默提示的 system 消息；未知意图
使用中性回合边界。trigger 内容与尾部位置在压缩后必须保持不变。
"""

import json
from typing import Any

from conversation.role.types import INITIATE, REACT, REPLY, Message


def _trigger_text(payload: dict[str, Any]) -> str:
    """优先渲染默认 text/goal 字段，其余开放字段序列化为 JSON。"""
    for key in ("text", "goal"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)


def render_trigger(
    intent_kind: str, payload: dict[str, Any]
) -> list[Message]:
    """把本次回合的触发原因渲染成尾部消息。"""
    text = _trigger_text(payload)
    if intent_kind == REPLY:
        return [Message("user", text)]
    if intent_kind == REACT:
        return [
            Message(
                "system",
                f"[你注意到]\n{text}\n\n"
                "你可以选择回应，也可以保持沉默（say 为 null）。",
            )
        ]
    if intent_kind == INITIATE:
        return [
            Message(
                "system",
                f"[你的目标]\n{text}\n\n"
                "你可以选择开口，也可以保持沉默（say 为 null）。",
            )
        ]
    return [Message("system", f"[回合边界]\n{text}")]
