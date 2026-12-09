"""外部文本规则示例：正则 placement 与宏替换，不进入框架核心。"""

from .plugin import TextRulesHost, TextRulesPlugin, install_text_rules
from .rules import PLACEMENTS, TextRule, TextRules

__all__ = [
    "PLACEMENTS",
    "TextRule",
    "TextRules",
    "TextRulesHost",
    "TextRulesPlugin",
    "install_text_rules",
]
