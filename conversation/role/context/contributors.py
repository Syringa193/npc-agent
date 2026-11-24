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

from conversation.role.protocols import ContextRolePort
from conversation.role.types import ContextContributor
from conversation.actions import ActionRegistry, default_action_registry
from conversation.types import EffectRegistry, Message, StabilityTier

from .trigger import trigger_text


def schema_hint(
    effect_registry: EffectRegistry | None = None,
    action_registry: ActionRegistry | None = None,
) -> str:
    """从动作/效果 codec 生成提示词 schema，避免提示词与解析器漂移。"""
    registry = action_registry or default_action_registry()
    actions = [
        {"type": name, "schema": schema}
        for name, schema in registry.schemas().items()
    ]
    effects = [
        {"kind": kind, "schema": schema}
        for kind, schema in (
            effect_registry.schemas().items()
            if effect_registry is not None
            else ()
        )
    ]
    return json.dumps(
        {
            "say": "...",
            "actions": actions,
            "effects": effects,
            "tools": [{"name": "...", "arguments": {}}],
        },
        ensure_ascii=False,
    )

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
    """框架级系统指令与输出 schema 提示。"""

    source = "system_instructions"
    tier = StabilityTier.STATIC

    def render(
        self,
        role: ContextRolePort,
        intent_kind: str,
        trigger: dict[str, Any],
        game_view: dict[str, Any] | None,
    ) -> list[Message]:
        """渲染系统指令块。"""
        return [
            Message(
                "system",
                SYSTEM_INSTRUCTIONS.format(
                    schema=schema_hint(role.effects, role.action_registry)
                ),
            )
        ]


class WorldLore:
    """世界观：所有角色共享且放在角色卡之前，不同角色可共享同一段缓存前缀。"""

    source = "world_lore"
    tier = StabilityTier.STATIC

    def __init__(self, lore: str) -> None:
        """保存共享世界观文本。"""
        self._lore = lore

    def render(
        self,
        role: ContextRolePort,
        intent_kind: str,
        trigger: dict[str, Any],
        game_view: dict[str, Any] | None,
    ) -> list[Message]:
        """渲染世界观块。"""
        return [Message("system", f"[世界观]\n{self._lore}")]


class RolePersona:
    """角色卡身份与人设。"""

    source = "role_card"
    tier = StabilityTier.STATIC

    def render(
        self,
        role: ContextRolePort,
        intent_kind: str,
        trigger: dict[str, Any],
        game_view: dict[str, Any] | None,
    ) -> list[Message]:
        """渲染角色卡块。"""
        card = role.card
        return [Message("system", f"[角色卡]\n名字：{card.name}\n{card.persona}")]


class RoleSecrets:
    """角色私有知识：只有本人知道的事，放在静态区，其他角色的上下文里不会出现。"""

    source = "role_secrets"
    tier = StabilityTier.STATIC

    def render(
        self,
        role: ContextRolePort,
        intent_kind: str,
        trigger: dict[str, Any],
        game_view: dict[str, Any] | None,
    ) -> list[Message]:
        """按开关渲染角色秘密。"""
        secrets = role.card.secrets
        if not secrets:
            return []
        lines = "\n".join(f"- {s}" for s in secrets)
        return [Message("system", f"[只有你自己知道]\n{lines}")]


class RoleGoals:
    """静态目标：来自角色卡，几乎不变，放在静态区。"""

    source = "role_goals"
    tier = StabilityTier.STATIC

    def render(
        self,
        role: ContextRolePort,
        intent_kind: str,
        trigger: dict[str, Any],
        game_view: dict[str, Any] | None,
    ) -> list[Message]:
        """按开关渲染静态目标。"""
        if not role.card.goals:
            return []
        return [
            Message(
                "system",
                "[你的长期目标]\n" + "\n".join(f"- {g}" for g in role.card.goals),
            )
        ]


class DialogueHistory:
    """把最近的中立历史条目渲染为消息，窗口由 contributor 配置决定。

    长时记忆/摘要不内置；需要时由开发者注册 contributor 提供。
    """

    source = "history"
    tier = StabilityTier.APPEND_ONLY

    def render(
        self,
        role: ContextRolePort,
        intent_kind: str,
        trigger: dict[str, Any],
        game_view: dict[str, Any] | None,
    ) -> list[Message]:
        """把最近的中立历史条目渲染成 LLM 消息。"""
        limit = max(0, int(role.profile.context.options.get("history_window", 20)))
        history = role.history[-limit:] if limit > 0 else role.history
        messages: list[Message] = []
        for entry in history:
            speaker = (
                "assistant"
                if entry.kind == "dialogue" and entry.source_id == role.id
                else "user"
            )
            messages.append(Message(speaker, trigger_text(entry.payload)))
        return messages


class GameStateContributor:
    """把游戏提供的角色已知状态渲染为易变上下文块。"""

    source = "game_view"
    tier = StabilityTier.VOLATILE

    def render(
        self,
        role: ContextRolePort,
        intent_kind: str,
        trigger: dict[str, Any],
        game_view: dict[str, Any] | None,
    ) -> list[Message]:
        """渲染角色已知游戏视图，跳过插件私有键。"""
        if not game_view:
            return []
        visible = {
            key: value
            for key, value in game_view.items()
            if not str(key).startswith("_")
        }
        snapshot = json.dumps(
            visible, ensure_ascii=False, sort_keys=True, default=str
        )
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
        GameStateContributor(),
    ]
