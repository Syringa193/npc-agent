"""Studio 的上下文装配：纯文本指令与统一事实台账。"""

from __future__ import annotations

from typing import Any

from conversation.role.context.builder import ContextBuilder
from conversation.role.protocols import ContextContributor, ContextRolePort
from conversation.role.context.sources import (
    DialogueHistory,
    GameStateContributor,
    RoleGoals,
    RolePersona,
    WorldLore,
    dialogue_sources,
)
from conversation.role.context.state import RoleStateContributor
from conversation.role.types import Message, StabilityTier
from studio.profiles import ProfileDefinition
from studio.project import FactSpec, StudioProject

_SPEECH_INSTRUCTIONS = """你是互动叙事或游戏中的角色。根据角色卡、已知事实、对话历史和当前输入，
保持角色一致，用自然语言回应。你不是旁白，不要替玩家做决定。
只输出一个 JSON 对象，格式：{"say":"角色说的话","actions":[],"effects":[],"tools":[]}。
say 可以是字符串或 null；选择沉默时使用 null。actions、effects、tools 始终为空数组。
当输入以"[你注意到]"开头时，你可以回应，也可以保持沉默。"""


class StudioInstructions:
    """纯说话模板使用的系统指令来源。"""

    source = "system_instructions"
    tier = StabilityTier.STATIC

    def __init__(self, mode: str) -> None:
        """保存项目模式，用于调整叙述边界。"""
        self._mode = mode

    def render(
        self,
        role: ContextRolePort,
        intent_kind: str,
        trigger: dict[str, Any],
        game_view: dict[str, Any] | None,
    ) -> list[Message]:
        """渲染纯文本角色的系统指令。"""
        suffix = (
            "当前项目是互动叙事，请聚焦人物对话与情节反馈。"
            if self._mode == "narrative"
            else ""
        )
        return [Message("system", _SPEECH_INSTRUCTIONS + suffix)]


class KnowledgeContributor:
    """只注入事实台账中该角色已经知道的信息。"""

    source = "known_facts"
    tier = StabilityTier.VOLATILE

    def __init__(
        self,
        facts: dict[str, FactSpec],
        known_by: dict[str, set[str]],
    ) -> None:
        """绑定事实定义与运行时知识持有关系。"""
        self._facts = facts
        self._known_by = known_by

    def render(
        self,
        role: ContextRolePort,
        intent_kind: str,
        trigger: dict[str, Any],
        game_view: dict[str, Any] | None,
    ) -> list[Message]:
        """渲染当前角色已知事实；未揭示内容不会出现。"""
        lines = [
            f"- {fact.text}"
            for fact_id, fact in sorted(self._facts.items())
            if role.id in self._known_by.get(fact_id, set())
        ]
        if not lines:
            return []
        return [Message("system", "[你已经知道的信息]\n" + "\n".join(lines))]


def build_context_builder(
    project: StudioProject,
    profile: ProfileDefinition,
    facts: dict[str, FactSpec],
    known_by: dict[str, set[str]],
) -> ContextBuilder:
    """按策略模板装配全局上下文来源。"""
    builder = ContextBuilder()
    if profile.speech_only:
        contributors: list[ContextContributor] = [StudioInstructions(project.mode)]
        if project.lore:
            contributors.append(WorldLore(project.lore))
        contributors.extend(
            [
                RolePersona(),
                RoleGoals(),
                KnowledgeContributor(facts, known_by),
                DialogueHistory(),
                GameStateContributor(),
            ]
        )
    else:
        contributors = list(dialogue_sources(project.lore))
        contributors.append(KnowledgeContributor(facts, known_by))
    contributors.append(RoleStateContributor())
    for contributor in contributors:
        builder.register(contributor)
    return builder
