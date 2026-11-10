"""回合契约：状态机 + 类型化事件流 + 回合结果（横切观测面）。

借鉴 pi 的两条经验：
1. 事件流是唯一的观测面——UI/日志/插件都订阅事件，不伸手进循环内部；
2. 事件是"已发生的事实"（只读、observe），想改内容必须走 transform/gate
   修改点，两类通道不混用。

状态机（存在 NpcSession.phase 上，同 NPC 串行所以无竞争）：

    IDLE -> BUILDING_CONTEXT -> REQUESTING_LLM -> PARSING -> DISPATCHING -> COMPLETED
      |                                                                    |
      +-> VETOED（event_received 闸门否决）          任意阶段 -> ABORTED（协作中止/取消）

降级不是状态：LLM 失败/输出不合法时发 FallbackUsed 事件，回合照常走完
（游戏对话不能卡死），终态仍是 COMPLETED。
"""

from dataclasses import dataclass
from enum import Enum
from typing import ClassVar

from npc_agent.shared.actions import Action, NpcResponse
from npc_agent.shared.context import ContextBlock
from npc_agent.shared.messages import LLMResponse


class TurnPhase(Enum):
    """一个对话回合的阶段。粗粒度观测用，不追求覆盖每条语句。"""

    IDLE = "idle"                          # 尚未开始过回合
    BUILDING_CONTEXT = "building_context"  # 组装上下文
    REQUESTING_LLM = "requesting_llm"      # 等待 LLM 响应
    PARSING = "parsing"                    # 清洗 + 解析 + 结果转换
    DISPATCHING = "dispatching"            # 入历史、分发动作、存档
    COMPLETED = "completed"                # 终态：正常结束（含降级）
    ABORTED = "aborted"                    # 终态：被中止，未入历史未分发
    VETOED = "vetoed"                      # 终态：入口闸门否决，回合未开始


class TurnAbortedError(Exception):
    """协作中止：session.abort() 置位后，循环在阶段边界检查抛出。

    硬打断（立刻中断进行中的 LLM 请求）用 asyncio 任务取消，
    管线捕获 CancelledError 后同样走 ABORTED 终态。
    """


@dataclass
class TurnResult:
    """一个对话回合的结果，也是 TurnCompleted 事件的载荷。"""

    npc_id: str
    response: NpcResponse
    executed: list[Action]
    blocks: list[ContextBlock]


# ---------------------------------------------------------------------------
# 类型化事件。每个事件带稳定 name（总线按 name 路由），全部 frozen。
# 订阅方式：hooks.on_event(TurnCompleted, fn) 或 hooks.on_observe("turn_completed", fn)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TurnStarted:
    name: ClassVar[str] = "turn_started"
    npc_id: str
    text: str


@dataclass(frozen=True)
class ContextBuilt:
    """上下文组装完成。blocks 带 hash/字数，是观测前缀缓存命中的窗口。"""

    name: ClassVar[str] = "context_built"
    npc_id: str
    blocks: tuple[ContextBlock, ...]
    message_count: int
    char_count: int


@dataclass(frozen=True)
class LLMResponseReceived:
    name: ClassVar[str] = "llm_response_received"
    npc_id: str
    response: LLMResponse


@dataclass(frozen=True)
class ResponseParsed:
    """解析 + after_parse 转换都完成后的最终响应（即将入历史/分发）。"""

    name: ClassVar[str] = "response_parsed"
    npc_id: str
    response: NpcResponse


@dataclass(frozen=True)
class FallbackUsed:
    """降级台词被启用。reason: provider_error | parse_error。"""

    name: ClassVar[str] = "fallback_used"
    npc_id: str
    reason: str
    say: str


@dataclass(frozen=True)
class ActionExecuted:
    name: ClassVar[str] = "action_executed"
    npc_id: str
    action: Action


@dataclass(frozen=True)
class ActionRejected:
    """by: gate（插件闸门否决）| game（游戏侧合理性检查拒绝）。"""

    name: ClassVar[str] = "action_rejected"
    npc_id: str
    action: Action
    by: str


@dataclass(frozen=True)
class TurnCompleted:
    name: ClassVar[str] = "turn_completed"
    npc_id: str
    result: TurnResult


@dataclass(frozen=True)
class TurnAborted:
    """phase 记录中止发生时所在的阶段。"""

    name: ClassVar[str] = "turn_aborted"
    npc_id: str
    phase: TurnPhase


@dataclass(frozen=True)
class TurnVetoed:
    name: ClassVar[str] = "turn_vetoed"
    npc_id: str
    text: str


TurnEvent = (
    TurnStarted
    | ContextBuilt
    | LLMResponseReceived
    | ResponseParsed
    | FallbackUsed
    | ActionExecuted
    | ActionRejected
    | TurnCompleted
    | TurnAborted
    | TurnVetoed
)