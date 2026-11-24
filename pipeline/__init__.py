"""连接层：把输入层、对话核心与输出层接起来。

对外只暴露 Pipeline；对话语义与回合生命周期都在 conversation/。
"""

from .core import Pipeline
from .presets import PresetStack, install_preset

__all__ = ["Pipeline", "PresetStack", "install_preset"]
