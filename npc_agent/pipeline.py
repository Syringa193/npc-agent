"""编排根：把三层接起来（入口闸门 -> 会话层 -> 输出层分发 -> 存档）。

这是组合根，唯一允许同时依赖三层的地方；各层本身只依赖 shared 与自己的
下游协议。管线推进 session.phase、在阶段边界发类型化事件、处理中止。

并行策略由调用方决定：相互独立的事件可以 asyncio.gather 并发调用 handle，
每个 NPC 内部有自己的锁保证串行；有依赖的事件就顺序 await。
"""

import asyncio
import logging

from npc_agent.conversation.agent.loop import run_turn
from npc_agent.conversation.context.builder import ContextBuilder
from npc_agent.conversation.provider.base import LLMProvider
from npc_agent.conversation.session.manager import SessionManager
from npc_agent.conversation.session.session import NpcSession
from npc_agent.inbound.port import GameInputPort
from npc_agent.outbound.dispatcher import ActionDispatcher
from npc_agent.shared.events import InboundEvent, PlayerSpoke, StateUpdate
from npc_agent.shared.hooks import HookBus
from npc_agent.shared.messages import LLMRequest
from npc_agent.shared.turn import (
    ContextBuilt,
    TurnAborted,
    TurnAbortedError,
    TurnCompleted,
    TurnPhase,
    TurnResult,
    TurnStarted,
    TurnVetoed,
)

log = logging.getLogger(__name__)


class NpcPipeline:
    def __init__(
        self,
        provider: LLMProvider,
        builder: ContextBuilder,
        sessions: SessionManager,
        dispatcher: ActionDispatcher,
        hooks: HookBus,
        game: GameInputPort,
    ) -> None:
        self._provider = provider
        self._builder = builder
        self._sessions = sessions
        self._dispatcher = dispatcher
        self._hooks = hooks
        self._game = game

    async def handle(self, event: InboundEvent) -> TurnResult | None:
        # 廉价路径：状态更新只改世界状态，不调 LLM
        if isinstance(event, StateUpdate):
            self._game.apply_state_update(event.updates)
            return None

        assert isinstance(event, PlayerSpoke)
        session = self._sessions.get(event.npc_id)
        if not await self._hooks.gate("event_received", event):
            session.phase = TurnPhase.VETOED
            await self._hooks.emit(TurnVetoed(event.npc_id, event.text))
            return None

        async with session.lock:  # 同 NPC 串行；跨 NPC 各自持锁可并行
            session.phase = TurnPhase.BUILDING_CONTEXT
            await self._hooks.emit(TurnStarted(event.npc_id, event.text))
            try:
                return await self._run_turn(event, session)
            except TurnAbortedError:
                return await self._abort(session)
            except asyncio.CancelledError:
                await self._abort(session)
                raise  # 任务取消必须向上传播，不能吞

    async def _run_turn(self, event: PlayerSpoke, session: NpcSession) -> TurnResult:
        # --- BUILDING_CONTEXT：插件可改组装结果（知识过滤、注入），只动尾部保缓存 ---
        build = self._builder.build(session, event, self._game.get_state())
        build = await self._hooks.transform("after_context_build", build)
        log.info(
            "[%s] 上下文: %s",
            event.npc_id,
            " | ".join(
                f"{b.source}#{b.content_hash}({b.char_count}字)" for b in build.blocks
            ),
        )
        await self._hooks.emit(
            ContextBuilt(
                event.npc_id,
                blocks=tuple(build.blocks),
                message_count=len(build.messages),
                char_count=sum(b.char_count for b in build.blocks),
            )
        )
        session.check_abort()

        response = await run_turn(
            LLMRequest(messages=build.messages), self._provider, self._hooks, session
        )
        session.check_abort()

        # --- DISPATCHING：入历史 -> 闸门+游戏侧校验分发 -> 存档 ---
        session.phase = TurnPhase.DISPATCHING
        session.append_turn(event.text, response.say)
        executed = await self._dispatcher.dispatch(session.character.id, response)
        self._sessions.save(session)
        result = TurnResult(
            npc_id=event.npc_id,
            response=response,
            executed=executed,
            blocks=build.blocks,
        )
        session.phase = TurnPhase.COMPLETED
        session.reset_abort()  # 回合已完成，丢弃分发期间迟到的中止请求
        await self._hooks.emit(TurnCompleted(event.npc_id, result))
        return result

    async def _abort(self, session: NpcSession) -> None:
        phase = session.phase
        session.phase = TurnPhase.ABORTED
        session.reset_abort()
        log.info("[%s] 回合中止于 %s", session.character.id, phase.value)
        await self._hooks.emit(TurnAborted(session.character.id, phase))
        return None