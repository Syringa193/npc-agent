"""内置上下文来源。每个都是独立的 Contributor，可单独替换或增补。

注意：序列化必须确定性（固定格式、稳定区不带时间戳），
一个字节的变化都会击穿其后的前缀缓存。
"""

import json
from typing import Any

from npc_agent.conversation.session.session import NpcSession
from npc_agent.shared.actions import schema_hint
from npc_agent.shared.context import StabilityTier
from npc_agent.shared.events import PlayerSpoke
from npc_agent.shared.messages import Message

SYSTEM_INSTRUCTIONS = """你是游戏中的 NPC 对话引擎。根据下面的世界观、角色卡、对话历史和当前状态，
产出该 NPC 对玩家的回应。保持角色一致，不要承认自己是 AI。
只输出一个 JSON 对象，不要输出任何其他内容。格式：
{schema}
say 是 NPC 说的话；actions 是伴随动作列表，可以为空数组。"""


class SystemInstructions:
    source = "system_instructions"
    tier = StabilityTier.STATIC

    def render(self, session: NpcSession, event: PlayerSpoke, state: dict[str, Any]) -> list[Message]:
        return [Message("system", SYSTEM_INSTRUCTIONS.format(schema=schema_hint()))]


class WorldLore:
    """世界观：全 NPC 共享且放在角色卡之前，不同 NPC 可共享同一段缓存前缀。"""

    source = "world_lore"
    tier = StabilityTier.STATIC

    def __init__(self, lore: str) -> None:
        self._lore = lore

    def render(self, session: NpcSession, event: PlayerSpoke, state: dict[str, Any]) -> list[Message]:
        return [Message("system", f"[世界观]\n{self._lore}")]


class CharacterPersona:
    source = "character"
    tier = StabilityTier.STATIC

    def render(self, session: NpcSession, event: PlayerSpoke, state: dict[str, Any]) -> list[Message]:
        card = session.character
        return [Message("system", f"[角色卡]\n名字：{card.name}\n{card.persona}")]


class History:
    """对话历史：只追加。压缩/摘要将来在此处做，且只在会话边界做。"""

    source = "history"
    tier = StabilityTier.APPEND_ONLY

    def render(self, session: NpcSession, event: PlayerSpoke, state: dict[str, Any]) -> list[Message]:
        return list(session.history)


class GameStateSnapshot:
    """易变槽：每轮变化的游戏状态，必须排在历史之后。

    将来做知识边界过滤（NPC 只知道自己感知到的事）就改这里。
    """

    source = "game_state"
    tier = StabilityTier.VOLATILE

    def render(self, session: NpcSession, event: PlayerSpoke, state: dict[str, Any]) -> list[Message]:
        snapshot = json.dumps(state, ensure_ascii=False, sort_keys=True)
        return [Message("system", f"[当前状态]\n{snapshot}")]


def default_contributors(world_lore: str) -> list:
    """默认装配顺序。扩展时往 builder 里 register 新来源即可。"""
    return [
        SystemInstructions(),
        WorldLore(world_lore),
        CharacterPersona(),
        History(),
        GameStateSnapshot(),
    ]