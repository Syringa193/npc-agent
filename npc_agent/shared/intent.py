"""回合意图：runtime 与角色激活策略之间的交流契约。

TurnIntent 回答“这个回合为什么发生”：
- reply：直接指向角色的对话；
- react：角色感知到环境事件；
- initiate：角色自主发起（由游戏/插件显式触发）。

要不要激活由节点与插件裁决；排队/预算/抢占由 scheduler 决定。
"""

from dataclasses import dataclass

from npc_agent.shared.inputs import EventKind, PerceivedEvent

REPLY = "reply"
REACT = "react"
INITIATE = "initiate"

PRIORITY_REPLY = 1000
PRIORITY_FORCED = 900
PRIORITY_INITIATE = 600
PRIORITY_PROPAGATED = 500

WHEN_BUSY_WAIT = "wait"
WHEN_BUSY_DROP = "drop_if_busy"

# 信号紧急度：游戏决定一条新输入如何对待目标角色的在途工作。
# 挂在 PerceivedEvent.urgency 上，由 runtime 准入解释，role 永远不知道。
# 空字符串 = 按 kind 默认（direct→steer，ambient→drop/wait，保持原行为）。
URGENCY_ABORT = "abort"      # 先丢弃当前+排队回合，再准入新输入
URGENCY_STEER = "steer"      # 保留调度许可，换意图原地重载（提交前）
URGENCY_QUEUE = "queue"      # 等当前回合提交后再开新回合，不重载
URGENCY_BARRIER = "barrier"  # 批次级：等整个 epoch settle 再处理；由数据面串行锁保证


@dataclass(frozen=True)
class TurnIntent:
    kind: str
    trigger: PerceivedEvent | None = None
    goal: str | None = None
    coalesce_key: str | None = None

    @classmethod
    def reply(cls, role_id: str, text: str, player_id: str = "player") -> "TurnIntent":
        trigger = PerceivedEvent(
            role_id=role_id,
            kind=EventKind.DIRECT_ADDRESS,
            description=text,
            source_id=player_id,
        )
        return cls(kind=REPLY, trigger=trigger)

    @classmethod
    def react(cls, event: PerceivedEvent, goal: str | None = None) -> "TurnIntent":
        return cls(
            kind=REACT,
            trigger=event,
            goal=goal,
            coalesce_key=f"react:{event.kind}:{event.source_id or ''}",
        )

    @classmethod
    def initiate(cls, role_id: str, goal: str) -> "TurnIntent":
        trigger = PerceivedEvent(
            role_id=role_id,
            kind=EventKind.TIMER,
            description=goal,
            source_id="self",
        )
        return cls(
            kind=INITIATE,
            trigger=trigger,
            goal=goal,
            coalesce_key=f"initiate:{role_id}:{goal}",
        )