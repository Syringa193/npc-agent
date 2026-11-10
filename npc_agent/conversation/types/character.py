"""NPC 属性定义。角色卡是纯数据，策划直接改 JSON，不需要碰代码。"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class CharacterCard:
    """一个 NPC 的静态属性。"""

    id: str
    name: str
    persona: str  # 性格 + 背景 + 说话风格
    fallback_lines: list[str] = field(default_factory=list)  # LLM 失败时的降级台词