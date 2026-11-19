"""把“本次为什么开口”渲染成上下文尾部消息。

reply 用 user 角色（直接对话）；react/initiate 用 system 角色（世界事实/内心
目标），并明确告诉模型可以沉默。静态提示词不变，缓存前缀不受意图类型影响。
"""

from npc_agent.shared.intent import INITIATE, REACT, REPLY, TurnIntent
from npc_agent.shared.llm_messages import Message


def render_trigger(intent: TurnIntent) -> list[Message]:
    if intent.kind == REPLY:
        text = intent.trigger.description if intent.trigger else ""
        return [Message("user", text)]
    if intent.kind == REACT:
        text = intent.trigger.description if intent.trigger else ""
        return [
            Message(
                "system",
                f"[你注意到]\n{text}\n\n你可以选择回应，也可以保持沉默（say 为 null）。",
            )
        ]
    if intent.kind == INITIATE:
        goal = intent.goal or "主动发起对话"
        return [
            Message(
                "system",
                f"[你的目标]\n{goal}\n\n你可以选择开口，也可以保持沉默（say 为 null）。",
            )
        ]
    text = intent.goal or (intent.trigger.description if intent.trigger else "")
    return [Message("system", f"[回合边界]\n{text}")]
