"""上下文块契约（缓存分层）。

缓存规则：前缀缓存按最长公共前缀命中，所以越稳定的块越靠前，
每轮会变的内容必须放尾部，否则击穿整段缓存。
新增上下文元素 = 注册一个新 Contributor，不改核心。
"""

import hashlib
from dataclasses import dataclass
from enum import IntEnum

from npc_agent.shared.llm_messages import Message


class StabilityTier(IntEnum):
    """稳定性层级，值越小越靠前。"""

    STATIC = 0       # 框架指令 / 世界观 / 角色卡：几乎不变
    SLOW = 1         # 长期记忆 / 关系摘要：会话间才变（预留）
    APPEND_ONLY = 2  # 对话历史：只追加、不重写
    VOLATILE = 3     # 场景感知 / 游戏状态快照：每轮变，必须在尾部


@dataclass(frozen=True)
class ContextBlock:
    """一个上下文来源渲染出的块。hash 与字数用于观测缓存命中情况。"""

    source: str
    tier: StabilityTier
    messages: tuple[Message, ...]

    @property
    def content_hash(self) -> str:
        raw = "\n".join(m.role + ":" + m.content for m in self.messages)
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]

    @property
    def char_count(self) -> int:
        return sum(len(m.content) for m in self.messages)
