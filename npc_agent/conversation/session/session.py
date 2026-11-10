"""NPC 会话：一个 NPC 一份历史 + 一把锁 + 回合状态。

并发模型：同一 NPC 的回合被锁串行化（后一句依赖前一句），
不同 NPC 各自持锁，调用方可 asyncio.gather 并行触发（互不影响的动作）。
会话是有状态外壳（对标 pi 的 Agent）：历史、锁、当前阶段都住在这里，
循环函数本身不持有状态。
"""

import asyncio

from npc_agent.conversation.types.character import CharacterCard
from npc_agent.shared.messages import Message
from npc_agent.shared.turn import TurnAbortedError, TurnPhase


class NpcSession:
    def __init__(self, character: CharacterCard, history: list[Message] | None = None) -> None:
        self.character = character
        self.history: list[Message] = list(history or [])
        self.lock = asyncio.Lock()
        self.phase = TurnPhase.IDLE  # 由管线/循环推进，终态保留到下一回合开始
        self._abort_requested = False

    @property
    def turn_count(self) -> int:
        return sum(1 for m in self.history if m.role == "user")

    def append_turn(self, player_text: str, npc_say: str | None) -> None:
        """历史只追加、不重写（缓存友好）。assistant 存 say 文本而非原始 JSON。"""
        self.history.append(Message("user", player_text))
        self.history.append(Message("assistant", npc_say or ""))

    def abort(self) -> None:
        """请求中止当前（或下一个）回合：循环在阶段边界抛出 TurnAbortedError。

        标志在被检查时消费；回合正常结束后迟到的请求会被管线清除。
        不打断进行中的 LLM 请求；要立刻中断请取消 asyncio 任务。
        """
        self._abort_requested = True

    def reset_abort(self) -> None:
        self._abort_requested = False

    def check_abort(self) -> None:
        if self._abort_requested:
            self._abort_requested = False  # 消费标志，下一回合不受残留影响
            raise TurnAbortedError(f"NPC {self.character.id} 回合被中止")