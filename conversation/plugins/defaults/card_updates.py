"""默认角色卡更新组件：把 update_card effect 交给角色域白名单接口。

卡片能改哪些字段由 RoleProfile.update_card 决定（id 不可变）；本组件只负责
把 effect.data 送进活角色，节点外壳不保留卡更新写入口。store 只持久化历史，
卡字段的内存外持久化由游戏侧负责。该 kind 不对 LLM 声明开放，只允许可信
调用方投递。
"""

from typing import Any

from conversation.types import Effect, EffectResult

UPDATE_CARD = "update_card"


def install_card_updates(api: Any) -> None:
    """注册 update_card 效果。"""

    def update(node, effect: Effect) -> EffectResult:
        """把卡更新载荷交给活角色，返回生效字段名。"""
        role = node.role
        if role is None:
            return EffectResult(False, "missing_role")
        applied = role.update_card(dict(effect.data))
        return EffectResult(False, "card_updated", applied)

    api.register_effect(UPDATE_CARD, update, "更新角色卡（角色域白名单）")
