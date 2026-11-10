"""输入层：适配外界游戏，提取有用信息传入内部。

职责边界：引擎事件 -> 中性事件（shared.events）、读取世界状态、输入校验、
廉价路径分流。具体游戏适配器暂缓，先立住边界协议。
"""

from .port import GameInputPort

__all__ = ["GameInputPort"]