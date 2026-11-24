"""测试用角色卡夹具。"""

from typing import Any

from conversation.role import RoleCard


def make_card(
    role_id: str = "x",
    *,
    name: str = "测试",
    persona: str = "设定",
    **card_kwargs: Any,
) -> RoleCard:
    """构造一张最小角色卡。"""
    return RoleCard(role_id, name, persona, **card_kwargs)
