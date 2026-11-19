"""信箱读取策略：有序、不覆盖，一个回合消费多少由策略决定。"""

from __future__ import annotations

from collections.abc import Callable

from npc_agent.conversation.graph.messages import GraphMessage

InboxPolicy = Callable[[str, list[GraphMessage]], list[GraphMessage]]


def merge_all_inbox(role_id: str, inbox: list[GraphMessage]) -> list[GraphMessage]:
    return sorted(inbox, key=lambda message: (message.epoch, message.seq))


def one_at_a_time_inbox(
    role_id: str, inbox: list[GraphMessage]
) -> list[GraphMessage]:
    ordered = sorted(inbox, key=lambda message: (message.epoch, message.seq))
    for index, message in enumerate(ordered):
        if message.activate:
            return ordered[: index + 1]
    return ordered[:1]
