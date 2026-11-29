"""把本次回合的开放触发载荷渲染为上下文尾部消息。

触发原因由投递方写入 payload，呈现方式由投递方单独声明；Role 不解释信息类别。
trigger 内容与尾部位置在压缩后必须保持不变。
"""

import json
from typing import Any

from conversation.role.types import Message


def _trigger_text(payload: dict[str, Any]) -> str:
    """优先渲染默认 text/goal 字段，其余开放字段序列化为 JSON。"""
    for key in ("text", "goal"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)


def render_trigger(
    payload: dict[str, Any], message_role: str = "system"
) -> list[Message]:
    """把本次回合的触发原因渲染成尾部消息。"""
    text = _trigger_text(payload)
    if message_role == "user":
        return [Message("user", text)]
    return [
        Message(
            "system",
            f"[本轮触发]\n{text}\n\n"
            "你可以选择回应，也可以保持沉默（say 为 null）。",
        )
    ]
