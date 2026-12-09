"""技能上下文来源：索引元数据常驻，正文只在技能激活后注入。"""

from __future__ import annotations

import logging
from typing import Any

from conversation.role.protocols import ContextRolePort
from conversation.role.types import Message, StabilityTier, TrustLevel

from .runtime import SkillRuntime

log = logging.getLogger(__name__)


class SkillIndexContributor:
    """把可用技能的 name/description/path 作为稳定索引注入上下文。"""

    source = "skill_index"
    tier = StabilityTier.STATIC
    order = 5

    def __init__(
        self,
        runtime: SkillRuntime,
        *,
        trust: TrustLevel = TrustLevel.SYSTEM,
        include_path: bool = True,
    ) -> None:
        """绑定运行时并配置索引信任级别与路径展示。"""
        self._runtime = runtime
        self.trust = trust
        self._include_path = include_path

    def render(
        self, role: ContextRolePort, trigger: dict[str, Any]
    ) -> list[Message]:
        """渲染可主动加载的技能清单；无技能时返回空列表。"""
        entries = self._runtime.index_entries(role.id)
        if not entries:
            return []
        lines = ["[可用技能]"]
        for meta in entries:
            line = f"- {meta.name}: {meta.description}"
            if self._include_path:
                line += f"（目录：{meta.path.parent}）"
            lines.append(line)
        lines.append("需要时调用 read_skill 读取完整说明。")
        return [Message("system", "\n".join(lines))]


class SkillBodyContributor:
    """把当前回合已激活技能的正文作为慢速系统资料注入。"""

    source = "skill_instructions"
    tier = StabilityTier.SLOW
    order = 0

    def __init__(
        self,
        runtime: SkillRuntime,
        *,
        trust: TrustLevel = TrustLevel.SYSTEM,
        max_chars: int = 24000,
        include_path: bool = True,
    ) -> None:
        """绑定运行时并限制单次正文总长度。"""
        self._runtime = runtime
        self.trust = trust
        self._max_chars = max(1, int(max_chars))
        self._include_path = include_path

    def render(
        self, role: ContextRolePort, trigger: dict[str, Any]
    ) -> list[Message]:
        """渲染已激活技能正文；未激活时不占正文空间。"""
        chunks: list[str] = []
        for meta in self._runtime.active(role.id):
            try:
                body = self._runtime.catalog.body(meta.name)
            except (KeyError, OSError):
                log.warning("技能正文读取失败: %s", meta.name)
                continue
            header = f"[技能说明：{meta.name}]"
            if self._include_path:
                header += f"\n目录：{meta.path.parent}"
            chunks.append(f"{header}\n{body}")
        if not chunks:
            return []
        text = "\n\n".join(chunks)
        if len(text) > self._max_chars:
            text = (
                text[: self._max_chars]
                + "\n...[技能正文已截断]"
            )
        return [Message("system", text)]


__all__ = ["SkillBodyContributor", "SkillIndexContributor"]
