"""图消息：角色之间传递的唯一信息形态。

信封携带 epoch/seq 等 runtime 时间标识；正文是类型化子类。
输出不是图消息，由 runtime 的 OutputGateway 直接交付给游戏。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from typing import ClassVar

from npc_agent.shared.internal_effect import InternalEffect
from npc_agent.shared.inputs import PerceivedEvent


@dataclass(frozen=True, kw_only=True)
class GraphMessage:
    source_id: str
    text: str = ""
    seq: int = 0
    epoch: int = 0
    turn_id: str = ""
    cascade_id: int = 0
    visible: bool = True
    activate: bool = False

    kind: ClassVar[str] = "message"

    def with_activation(self, activate: bool = True) -> "GraphMessage":
        return replace(self, activate=activate)


@dataclass(frozen=True, kw_only=True)
class PerceivedMessage(GraphMessage):
    """外界事件进入图。reply 是同步调用方等待回合结果的回执通道。"""

    event: PerceivedEvent
    reply: asyncio.Future | None = None

    kind: ClassVar[str] = "inbound"


@dataclass(frozen=True, kw_only=True)
class SpeechMessage(GraphMessage):
    """角色提交的一句话，沿出边传播。"""

    kind: ClassVar[str] = "speech"


@dataclass(frozen=True, kw_only=True)
class EffectMessage(GraphMessage):
    """角色之间的一条内部效果；是否应用由目标节点的效果注册表决定。"""

    effect: InternalEffect

    kind: ClassVar[str] = "effect"

    @classmethod
    def from_effect(
        cls,
        effect: InternalEffect,
        *,
        source_id: str,
        seq: int = 0,
        epoch: int = 0,
        turn_id: str = "",
        cascade_id: int = 0,
    ) -> "EffectMessage":
        return cls(
            source_id=source_id,
            text=effect.text,
            seq=seq,
            epoch=epoch,
            turn_id=turn_id,
            cascade_id=cascade_id,
            effect=effect,
        )
