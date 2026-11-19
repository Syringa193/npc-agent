"""角色层载荷（第三层 hooks 所在层）。

types.py 与 hooks/ 同级：hooks 插件、context 组装器与 role 内部共用这里的
契约类型。只放跨模块的 DTO/协议；带解析与行为的领域类留在各自功能模块。
模型/工具钩子直接复用 provider 与 capability 的中立契约。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from npc_agent.shared.context_block import ContextBlock, StabilityTier
from npc_agent.shared.llm_messages import Message

if TYPE_CHECKING:
    from npc_agent.conversation.protocols import ContextRolePort
    from npc_agent.shared.intent import TurnIntent


@dataclass
class ContextBuild:
    """上下文组装结果：交给 LLM 的消息序列 + 观测用块明细。"""

    messages: list[Message]
    blocks: list[ContextBlock]


class ContextContributor(Protocol):
    """一个上下文来源。按 StabilityTier 排序，越稳定越靠前。"""

    source: str
    tier: StabilityTier

    def render(
        self, role: "ContextRolePort", intent: "TurnIntent", game_view: dict[str, Any]
    ) -> list[Message]: ...
