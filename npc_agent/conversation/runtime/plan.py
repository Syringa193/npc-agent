"""一次 epoch 的执行计划与统一输出。

EpochPlan 是叠加在持久拓扑上的本次计划，不替换世界关系图。
RuntimeOutput 是对话层交给游戏的唯一输出形态。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

from npc_agent.shared.inputs import PerceivedEvent
from npc_agent.shared.response import RoleResponse
from npc_agent.shared.turn import TurnResult, TurnToken


@dataclass(frozen=True)
class Delivery:
    target_id: str
    event: PerceivedEvent
    reply: asyncio.Future | None = None


@dataclass
class EpochPlan:
    epoch: int
    cascade_id: int
    deliveries: list[Delivery] = field(default_factory=list)


@dataclass(frozen=True)
class RuntimeOutput:
    role_id: str
    response: RoleResponse
    token: TurnToken
    result: TurnResult
    epoch: int
