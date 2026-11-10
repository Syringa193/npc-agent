"""会话层内部子块之间的交流定义。

只放真正属于本层的类型：NPC 属性（CharacterCard）、组装结果（ContextBuild）。
跨层共享的中性类型（Message/ContextBlock 等）在 npc_agent.shared。
"""

from .character import CharacterCard
from .context import ContextBuild

__all__ = ["CharacterCard", "ContextBuild"]