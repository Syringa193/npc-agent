"""接口层（第一层）的边界载荷。

只放边界钩子签名里用到的类型；钩子总线与实现留在 boundary.py，
表层插件与角色钩子的载荷不在这里。
"""

from __future__ import annotations

from dataclasses import dataclass

from conversation.actions import Action


@dataclass(frozen=True)
class ActionContext:
    """动作交给游戏之前，边界钩子看到的载荷。"""

    role_id: str
    action: Action
    action_id: str = ""
