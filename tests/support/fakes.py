"""功能测试共享替身：最小 provider、回合宿主与悬空记录构造。"""

from __future__ import annotations

from conversation.role.protocols import AgentTurnHost
from conversation.role.types import (
    LLMRequest,
    LLMResponse,
    ToolCall,
    TurnPhase,
    TurnToken,
)


class ToolThenSpeechProvider:
    """首轮请求工具，次轮返回固定台词并保留请求快照。"""

    def __init__(self, tool_name: str = "look") -> None:
        """绑定首轮工具名并创建请求列表。"""
        self.tool_name = tool_name
        self.requests: list[LLMRequest] = []

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """按请求次数返回工具调用或最终台词。"""
        self.requests.append(request)
        if len(self.requests) == 1:
            return LLMResponse(
                text="",
                tool_calls=[ToolCall("call:1", self.tool_name, {})],
            )
        return LLMResponse(text='{"say": "done", "actions": []}')


class NumberedProvider:
    """每次返回递增发言，便于断言会议顺序。"""

    def __init__(self) -> None:
        """初始化调用计数。"""
        self.calls = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """返回一句带序号的发言。"""
        self.calls += 1
        return LLMResponse(
            text=f'{{"say": "发言{self.calls}", "actions": []}}'
        )


class RoleTurnHost(AgentTurnHost):
    """RoleAgent 需要的最小回合宿主；不中止也不淘汰令牌。"""

    def __init__(self, token: TurnToken) -> None:
        """保存当前令牌与观测相位。"""
        self._token = token
        self._phase = TurnPhase.IDLE

    @property
    def phase(self) -> TurnPhase:
        """返回当前观测相位。"""
        return self._phase

    @property
    def current_token(self) -> TurnToken:
        """返回当前回合令牌。"""
        return self._token

    def advance_phase(self, phase: TurnPhase) -> None:
        """记录观测相位。"""
        self._phase = phase

    def raise_if_aborted(self) -> None:
        """测试宿主不中止回合。"""
        return None

    def raise_if_token_invalid(self, token: TurnToken) -> None:
        """测试宿主不淘汰令牌。"""
        return None


def perceive_trigger(
    role_id: str,
    text: str,
    *,
    meta: dict | None = None,
    source_id: str = "game",
    activation: str = "auto",
) -> dict:
    """构造一条最小 perceive Effect 的持久化形状。"""
    return {
        "source_id": source_id,
        "target_id": role_id,
        "kind": "perceive",
        "data": {"text": text},
        "message_role": "system",
        "activation": activation,
        "preempt": False,
        "reason": "",
        "meta": dict(meta or {}),
        "idempotency_key": "",
    }


def suspended_turn(
    role_id: str,
    turn_id: str,
    text: str,
    *,
    turn_seq: int = 999,
    meta: dict | None = None,
    observation_seq: int = 0,
    required: bool = False,
) -> dict:
    """构造一条未完成 Turn 的 turn_started 记录数据。"""
    return {
        "role_id": role_id,
        "turn_id": turn_id,
        "turn_seq": turn_seq,
        "trigger": perceive_trigger(role_id, text, meta=meta),
        "observation_seq": observation_seq,
        "required": required,
        "meta": dict(meta or {}),
    }
