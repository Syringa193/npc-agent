"""上下文来源：定义来源身份、管理注册，并提供默认来源目录。

每个来源只拥有 source 名、tier、可选 order 与数据提取逻辑；消息格式化委托
给 render.py。来源的注册、按策略筛选与同层排序由 ContextSources 负责。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from conversation.role.protocols import ContextContributor, ContextRolePort
from conversation.role.types import (
    ContextPolicy,
    Message,
    StabilityTier,
    TrustLevel,
)

from .render import (
    render_dialogue_history,
    render_game_view,
    render_role_goals,
    render_role_persona,
    render_role_secrets,
    render_role_state,
    render_system_instructions,
    render_world_lore,
)

HISTORY_WINDOW_OPTION = "history_window"


def _source_order_key(
    item: tuple[int, ContextContributor], ranks: dict[str, int]
) -> tuple[int, int, int, float, int]:
    """生成层内排序键；策略顺序优先，其次显式 order，缺省排最后。"""
    index, contributor = item
    rank = ranks.get(contributor.source)
    if rank is not None:
        return (contributor.tier, 0, rank, 0, index)
    order = getattr(contributor, "order", None)
    if order is None:
        return (contributor.tier, 1, 1, 0, index)
    return (contributor.tier, 1, 0, order, index)


class ContextSources:
    """维护上下文来源，并按 ContextPolicy 给出稳定的渲染顺序。"""

    def __init__(self) -> None:
        """创建空来源列表。"""
        self._contributors: list[ContextContributor] = []

    def register(self, contributor: ContextContributor) -> Callable[[], None]:
        """注册长期来源，返回撤销函数。"""
        self._contributors.append(contributor)

        def remove() -> None:
            """从来源列表中移除该注册。"""
            if contributor in self._contributors:
                self._contributors.remove(contributor)

        return remove

    def ordered(self, policy: ContextPolicy) -> list[ContextContributor]:
        """按策略过滤来源，并在每个稳定性层级内稳定排序。"""
        contributors = list(self._contributors)
        if policy.allowed_sources is not None:
            allowed = set(policy.allowed_sources)
            contributors = [c for c in contributors if c.source in allowed]

        ranks: dict[str, int] = {}
        for rank, source in enumerate(policy.source_order or ()):
            ranks.setdefault(source, rank)
        indexed = list(enumerate(contributors))
        indexed.sort(key=lambda item: _source_order_key(item, ranks))
        return [contributor for _, contributor in indexed]


class SystemInstructions:
    """默认系统指令与输出 schema 提示。"""

    source = "system_instructions"
    tier = StabilityTier.STATIC
    trust = TrustLevel.SYSTEM
    order = 0

    def render(
        self,
        role: ContextRolePort,
        trigger: dict[str, Any],
    ) -> list[Message]:
        """渲染系统指令块。"""
        return render_system_instructions(role.response_schema())


class WorldLore:
    """世界观：所有角色共享且放在角色卡之前，不同角色可共享同一段缓存前缀。"""

    source = "world_lore"
    tier = StabilityTier.STATIC
    trust = TrustLevel.GAME
    order = 10

    def __init__(self, lore: str) -> None:
        """保存共享世界观文本。"""
        self._lore = lore

    def render(
        self,
        role: ContextRolePort,
        trigger: dict[str, Any],
    ) -> list[Message]:
        """渲染世界观块。"""
        return render_world_lore(self._lore)


class RolePersona:
    """角色卡身份与人设。"""

    source = "role_card"
    tier = StabilityTier.STATIC
    trust = TrustLevel.SYSTEM
    order = 20

    def render(
        self,
        role: ContextRolePort,
        trigger: dict[str, Any],
    ) -> list[Message]:
        """渲染角色卡块。"""
        card = role.card
        return render_role_persona(card.name, card.persona)


class RoleSecrets:
    """角色私有知识：只有本人知道的事，放在静态区，其他角色的上下文里不会出现。"""

    source = "role_secrets"
    tier = StabilityTier.STATIC
    trust = TrustLevel.SYSTEM
    order = 30

    def render(
        self,
        role: ContextRolePort,
        trigger: dict[str, Any],
    ) -> list[Message]:
        """渲染角色秘密；没有秘密时返回空列表。"""
        return render_role_secrets(role.card.secrets)


class RoleGoals:
    """静态目标：来自角色卡，几乎不变，放在静态区。"""

    source = "role_goals"
    tier = StabilityTier.STATIC
    trust = TrustLevel.SYSTEM
    order = 40

    def render(
        self,
        role: ContextRolePort,
        trigger: dict[str, Any],
    ) -> list[Message]:
        """渲染角色静态目标；没有目标时返回空列表。"""
        return render_role_goals(role.card.goals)


class DialogueHistory:
    """把最近的角色视角历史组装为消息，窗口由角色上下文策略决定。

    每条历史在写入时已经确定 lane/text/trust；这里只做窗口裁剪与组装，
    信任边界由 render_history 按条目应用，块自身保持 SYSTEM 避免二次加前缀。
    """

    source = "history"
    tier = StabilityTier.APPEND_ONLY
    trust = TrustLevel.SYSTEM
    order = 0

    def render(
        self,
        role: ContextRolePort,
        trigger: dict[str, Any],
    ) -> list[Message]:
        """把最近的中立历史条目渲染成 LLM 消息。"""
        raw_limit = role.context_policy.options.get(
            HISTORY_WINDOW_OPTION, 20
        )
        try:
            limit = max(0, int(raw_limit))
        except (TypeError, ValueError):
            limit = 20
        if limit <= 0:
            return []
        return render_dialogue_history(role.history_snapshot(limit), limit)


class GameViewContributor:
    """把游戏提供的角色已知状态渲染为易变上下文块。"""

    source = "game_view"
    tier = StabilityTier.VOLATILE
    trust = TrustLevel.GAME
    order = 0

    def render(
        self,
        role: ContextRolePort,
        trigger: dict[str, Any],
    ) -> list[Message]:
        """渲染 trigger 中的角色已知游戏视图；可见性过滤由游戏负责。"""
        return render_game_view(trigger)


class RoleStateContributor(ContextContributor):
    """把 trigger 中的角色状态按固定顺序渲染为易变上下文。

    只读取当前角色已知视图，不访问世界全量状态；场景、关系、情绪、目标、承诺
    与证据各自拥有稳定标签，最终统一受字符预算限制。
    """

    source = "role_state"
    tier = StabilityTier.VOLATILE
    trust = TrustLevel.GAME
    order = 30

    def __init__(self, *, max_chars: int = 800) -> None:
        """保存角色状态渲染长度上限。"""
        self._max_chars = max_chars

    def render(
        self,
        role: ContextRolePort,
        trigger: dict[str, Any],
    ) -> list[Message]:
        """按固定顺序渲染易变状态。"""
        return render_role_state(trigger, self._max_chars)


def dialogue_sources(world_lore: str) -> list[ContextContributor]:
    """返回 NPC 对话上下文的默认来源；由装配方显式注册。"""
    return [
        SystemInstructions(),
        WorldLore(world_lore),
        RolePersona(),
        RoleSecrets(),
        RoleGoals(),
        DialogueHistory(),
        GameViewContributor(),
    ]


__all__ = [
    "ContextSources",
    "DialogueHistory",
    "GameViewContributor",
    "RoleGoals",
    "RolePersona",
    "RoleSecrets",
    "RoleStateContributor",
    "SystemInstructions",
    "WorldLore",
    "dialogue_sources",
]
