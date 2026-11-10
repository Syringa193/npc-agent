"""上下文组装结果：context 子块交给 agent 子块的交流契约。"""

from dataclasses import dataclass

from npc_agent.shared.context import ContextBlock
from npc_agent.shared.messages import Message


@dataclass
class ContextBuild:
    messages: list[Message]      # 交给 LLM 的最终消息序列
    blocks: list[ContextBlock]   # 组装明细，用于观测（hash/字数）