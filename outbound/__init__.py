"""输出层：把 AI 的中性响应转换成游戏能理解的行为。

职责边界：不可信输出的 fail-closed 校验（解析已在会话层做过，这里再做
动作闸门 + 游戏侧合理性检查），再交给引擎执行。格式转换只是最外层皮，
校验才是核心——LLM 输出永远不能绕过检查直接驱动游戏。
"""

from .dispatcher import ActionDispatcher
from .output_port import GameOutputPort

__all__ = ["ActionDispatcher", "GameOutputPort"]
