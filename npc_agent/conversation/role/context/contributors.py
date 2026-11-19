"""内置上下文来源。每个都是独立的 Contributor，可单独替换或增补。

注意：序列化必须确定性（固定格式、稳定区不带时间戳），
一个字节的变化都会击穿其后的前缀缓存。

分层原则：
- STATIC：框架指令、世界观、角色卡、角色秘密、静态目标（几乎不变）
- APPEND_ONLY：对话历史（只追加）
- VOLATILE：游戏状态（每轮变，必须在尾部）

长期记忆/检索/心情等不内置：开发者注册自己的 Contributor 即可加入，
核心零改动。角色“知道什么”由游戏经 game_view 或自定义 contributor 提供。
"""

import json
from typing import Any

from npc_agent.conversation.protocols import ContextRolePort
from npc_agent.conversation.role.types import ContextContributor
from npc_agent.shared.response import schema_hint
from npc_agent.shared.context_block import StabilityTier
from npc_agent.shared.intent import TurnIntent
from npc_agent.shared.llm_messages import Message

SYSTEM_INSTRUCTIONS = """你是游戏中的 NPC 对话引擎。根据下面的世界观、角色卡、对话历史和当前状态，
产出该 NPC 的回应。保持角色一致，不要承认自己是 AI。
只输出一个 JSON 对象，不要输出任何其他内容。格式：
{schema}
say 是 NPC 说的话；如果本回合选择沉默，say 为 null。
actions 是伴随动作列表，可以为空数组。
effects 是可选的内部影响列表，没有权限时会被忽略。
tools 是可选的工具调用列表；需要外部信息时只输出 tools（say 为 null），
工具结果会再次提供给你。没有权限的工具会被拒绝。
当上下文出现"[你注意到]"时，表示你感知到了某个事件，你可以回应，也可以保持沉默。"""


class SystemInstructions:
    source = "system_instructions"
    tier = StabilityTier.STATIC

    def render(
        self, role: ContextRolePort, intent: TurnIntent, game_view: dict[str, Any]
    ) -> list[Message]:
        return [
            Message(
                "system",
                SYSTEM_INSTRUCTIONS.format(
                    schema=schema_hint(role.effect_kinds, role.action_registry)
                ),
            )
        ]


class WorldLore:
    """世界观：所有角色共享且放在角色卡之前，不同角色可共享同一段缓存前缀。"""

    source = "world_lore"
    tier = StabilityTier.STATIC

    def __init__(self, lore: str) -> None:
        self._lore = lore

    def render(
        self, role: ContextRolePort, intent: TurnIntent, game_view: dict[str, Any]
    ) -> list[Message]:
        return [Message("system", f"[世界观]\n{self._lore}")]


class RolePersona:
    source = "role_card"
    tier = StabilityTier.STATIC

    def render(
        self, role: ContextRolePort, intent: TurnIntent, game_view: dict[str, Any]
    ) -> list[Message]:
        card = role.card
        return [Message("system", f"[角色卡]\n名字：{card.name}\n{card.persona}")]


class RoleSecrets:
    """角色私有知识：只有本人知道的事，放在静态区，其他角色的上下文里不会出现。"""

    source = "role_secrets"
    tier = StabilityTier.STATIC

    def render(
        self, role: ContextRolePort, intent: TurnIntent, game_view: dict[str, Any]
    ) -> list[Message]:
        secrets = role.card.secrets
        if not secrets or not role.profile.context.include_secrets:
            return []
        lines = "\n".join(f"- {s}" for s in secrets)
        return [Message("system", f"[只有你自己知道]\n{lines}")]


class RoleGoals:
    """静态目标：来自角色卡，几乎不变，放在静态区。"""

    source = "role_goals"
    tier = StabilityTier.STATIC

    def render(
        self, role: ContextRolePort, intent: TurnIntent, game_view: dict[str, Any]
    ) -> list[Message]:
        if not role.profile.context.include_goals or not role.card.goals:
            return []
        return [
            Message(
                "system",
                "[你的长期目标]\n" + "\n".join(f"- {g}" for g in role.card.goals),
            )
        ]


class DialogueHistory:
    """原始对话历史：只追加，但只取最近 context.history_window 条。

    长时记忆/摘要不内置；需要时由开发者注册 contributor 提供。
    """

    source = "history"
    tier = StabilityTier.APPEND_ONLY

    def render(
        self, role: ContextRolePort, intent: TurnIntent, game_view: dict[str, Any]
    ) -> list[Message]:
        limit = role.profile.context.history_window
        history = role.history[-limit:] if limit > 0 else role.history
        return list(history)


class GameView:
    """易变槽：游戏侧提供的 per-role 状态视图，必须排在历史之后。

    知识边界在游戏侧收口：pipeline 只把 GameInputPort.get_role_view(role_id) 传进来，
    世界真实状态（get_world_state）只供调试/UI，不进任何角色的上下文。
    """

    source = "game_view"
    tier = StabilityTier.VOLATILE

    def render(
        self, role: ContextRolePort, intent: TurnIntent, game_view: dict[str, Any]
    ) -> list[Message]:
        if not role.profile.context.include_game_view:
            return []
        snapshot = json.dumps(game_view, ensure_ascii=False, sort_keys=True)
        return [Message("system", f"[当前状态]\n{snapshot}")]


def default_contributors(world_lore: str) -> list[ContextContributor]:
    """默认装配顺序。扩展时往 builder 里 register 新来源即可。"""
    return [
        SystemInstructions(),
        WorldLore(world_lore),
        RolePersona(),
        RoleSecrets(),
        RoleGoals(),
        DialogueHistory(),
        GameView(),
    ]