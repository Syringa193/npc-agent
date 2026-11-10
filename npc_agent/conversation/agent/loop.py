"""Agent 主循环：请求 -> LLM -> 清洗 -> 解析 -> 结果转换。

对标 pi 的 agent-loop：无状态函数，所有状态经参数传入（session 是有状态
外壳），便于测试与回放。阶段推进写在 session.phase 上，事实经类型化事件
发出，插件只能在标注的修改点改内容。

当前是单步循环。将来需要 tools 时，在"解析成功"之后插入
"执行工具 -> 回填消息 -> 回到 REQUESTING_LLM"的内层循环（pi 的双层 while），
管线其余部分不用动。重试/流式属于 provider 层职责，这里保持单次请求。

失败一律降级到角色 fallback 台词并发 FallbackUsed 事件——游戏对话不能卡死。
中止（协作 abort / 任务取消）在阶段边界检查，未入历史、未分发。
"""

import logging
import random

from npc_agent.conversation.provider.base import LLMProvider
from npc_agent.conversation.session.session import NpcSession
from npc_agent.shared.actions import NpcResponse, ResponseParseError, parse_response
from npc_agent.shared.hooks import HookBus
from npc_agent.shared.messages import LLMRequest
from npc_agent.shared.turn import (
    FallbackUsed,
    LLMResponseReceived,
    ResponseParsed,
    TurnPhase,
)

log = logging.getLogger(__name__)


async def run_turn(
    request: LLMRequest,
    provider: LLMProvider,
    hooks: HookBus,
    session: NpcSession,
) -> NpcResponse:
    npc_id = session.character.id

    # --- REQUESTING_LLM：插件可改最终请求（模型路由、温度、尾部消息） ---
    session.phase = TurnPhase.REQUESTING_LLM
    request = await hooks.transform("before_llm_request", request)
    session.check_abort()
    try:
        resp = await provider.complete(request)
    except Exception:
        log.exception("[%s] provider 调用失败 -> 降级台词", npc_id)
        return await _fallback(session, hooks, "provider_error")
    await hooks.emit(LLMResponseReceived(npc_id, resp))
    session.check_abort()

    # --- PARSING：清洗原始文本 -> fail-closed 解析 -> 插件改最终结果 ---
    session.phase = TurnPhase.PARSING
    raw = await hooks.transform("before_parse", resp.text)
    try:
        response = parse_response(raw)
    except ResponseParseError:
        log.warning("[%s] LLM 输出不合法 -> 降级台词: %.100s", npc_id, resp.text)
        return await _fallback(session, hooks, "parse_error")
    response = await hooks.transform("after_parse", response)
    session.check_abort()
    await hooks.emit(ResponseParsed(npc_id, response))
    return response


async def _fallback(session: NpcSession, hooks: HookBus, reason: str) -> NpcResponse:
    lines = session.character.fallback_lines
    say = random.choice(lines) if lines else "……"
    await hooks.emit(FallbackUsed(session.character.id, reason, say))
    return NpcResponse(say=say, actions=[])