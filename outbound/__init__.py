"""输出层：把 AI 的中性响应转换成游戏能理解的行为。

Runtime 已把模型输出解析为 GameResponse；本层只负责 fail-closed 动作闸门、
游戏侧合理性检查和引擎执行。LLM 输出不能绕过这两道检查直接驱动游戏。
"""

from .dispatcher import ActionDispatcher
from .output_port import ActionResult, GameOutputPort, StreamingGameOutputPort

__all__ = [
    "ActionDispatcher",
    "ActionResult",
    "GameOutputPort",
    "StreamingGameOutputPort",
]
