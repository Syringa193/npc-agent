"""角色卡：由内容 JSON 提供的静态属性。

角色卡是纯数据，策划直接改 JSON；运行时的行为策略在 RoleProfile 中装配。
plugin_config 是通用的插件配置袋（如 activation/influence），核心不解释其内容，
由对应参考插件读取。
"""

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class RoleCard:
    """一个角色的静态内容：身份、人设、目标、秘密与配置。"""

    id: str
    name: str
    persona: str
    fallback_lines: list[str] = field(default_factory=list)
    goals: list[str] = field(default_factory=list)
    secrets: list[str] = field(default_factory=list)
    context_config: dict[str, Any] = field(default_factory=dict)
    queue_config: dict[str, Any] = field(default_factory=dict)
    tool_config: dict[str, Any] = field(default_factory=dict)
    plugin_config: dict[str, Any] = field(default_factory=dict)