"""角色的动态运行时：激活、inbox、回合态与调度桥。

图不再持有角色运行时对象；每个角色在 runtime 里有一份 RoleRuntime。它仍是
runtime 写 Role 的唯一桥：准入、记忆、提交、效果都由这里调用 Role API。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from typing import TYPE_CHECKING

from npc_agent.conversation.graph.messages import GraphMessage, PerceivedMessage
from npc_agent.conversation.plugins.projection import ReadOnlyRole
from npc_agent.conversation.plugins.types import ActivationContext
from npc_agent.conversation.runtime.role_state import RoleState, ActivationState
from npc_agent.conversation.runtime.turn_runner import TurnRunner
from npc_agent.conversation.runtime.turn_state import TurnState
from npc_agent.conversation.scheduler.request import TurnRequest, QueuePolicy
from npc_agent.shared.internal_effect import InternalEffect
from npc_agent.shared.events import EventStream
from npc_agent.shared.inputs import EventKind, Interrupt, PerceivedEvent
from npc_agent.shared.intent import (
    PRIORITY_FORCED,
    PRIORITY_PROPAGATED,
    PRIORITY_REPLY,
    REACT,
    REPLY,
    URGENCY_ABORT,
    URGENCY_QUEUE,
    URGENCY_STEER,
    WHEN_BUSY_DROP,
    WHEN_BUSY_WAIT,
    TurnIntent,
)
from npc_agent.shared.start_mode import StartMode
from npc_agent.shared.turn import (
    InboxConsumed,
    MessageReceived,
    TurnAbortedError,
    TurnAdmitted,
    TurnPhase,
    TurnReloaded,
    TurnResult,
    TurnSteered,
    TurnToken,
)

if TYPE_CHECKING:
    from npc_agent.conversation.plugins.gates import GateChain
    from npc_agent.conversation.runtime.runtime import ConversationRuntime
    from npc_agent.conversation.scheduler.request import TurnRequest, QueuePolicy

log = logging.getLogger(__name__)


class RoleRuntime(RoleState):
    def __init__(
        self,
        role_id: str,
        *,
        roles,
        runtime: "ConversationRuntime",
        events: EventStream,
        activation_gate: "GateChain",
        queue_policy: "QueuePolicy",
        enabled: bool = True,
    ) -> None:
        super().__init__(role_id, enabled=enabled)
        self._roles = roles
        self._runtime = runtime
        self._scheduler = runtime.scheduler
        self._events = events
        self._activation_gate = activation_gate
        self._queue_policy = queue_policy
        self._loop: asyncio.Task | None = None
        self._intake_tasks: set[asyncio.Task] = set()
        self._inner_task: asyncio.Task | None = None
        self._steer_intents: list[TurnIntent] = []
        self._steer_cascade: int = 0
        self._steer_futures: list[asyncio.Future] = []
        self.turn = TurnState()
        self._runner = TurnRunner(self)

    @property
    def queue_policy(self) -> "QueuePolicy":
        return self._queue_policy

    @property
    def runtime(self) -> "ConversationRuntime":
        return self._runtime

    @property
    def topology(self):
        return self._runtime.topology

    @property
    def scheduler(self):
        return self._scheduler

    @property
    def events(self) -> EventStream:
        return self._events

    @property
    def role(self):
        return self._roles.get(self.id)

    # -- 回合态 ----------------------------------------------------------
    @property
    def phase(self) -> TurnPhase:
        return self.turn.phase

    @phase.setter
    def phase(self, value: TurnPhase) -> None:
        self.turn.phase = value

    @property
    def activation(self) -> int:
        return self.turn.activation

    @property
    def current_token(self) -> TurnToken | None:
        return self.turn.current_token

    @current_token.setter
    def current_token(self, value: TurnToken | None) -> None:
        self.turn.current_token = value

    @property
    def current_task(self) -> asyncio.Task | None:
        return self.turn.current_task

    @current_task.setter
    def current_task(self, value: asyncio.Task | None) -> None:
        self.turn.current_task = value

    def bump_activation(self) -> int:
        self.turn.activation = self._runtime.clock.next_activation(self.id)
        return self.turn.activation

    def request_abort(self, reason: str = "aborted") -> None:
        self.turn.request_abort(reason)

    def reset_abort(self) -> None:
        self.turn.reset_abort()

    def raise_if_aborted(self) -> None:
        self.turn.raise_if_aborted()

    def raise_if_token_invalid(self, token: TurnToken) -> None:
        self.turn.raise_if_token_invalid(token)

    def set_start_mode(self, mode: StartMode) -> None:
        role = self._roles.get(self.id)
        if role is None:
            return
        role.set_start_mode(mode)
        role.save()

    def snapshot(self) -> dict:
        return {
            **super().snapshot(),
            **self.turn.snapshot(),
            "activation": self.activation,
        }

    # -- 激活 ------------------------------------------------------------
    def activate(self, cause: str = "") -> bool:
        role = self._roles.get(self.id)
        if role is not None and role.start_mode is StartMode.OFF:
            return False
        newly = super().activate()
        if newly:
            self.bump_activation()
            self._wake()
        return newly

    def receive(
        self,
        message: GraphMessage,
        *,
        keep: bool = True,
        activate: bool = False,
    ) -> None:
        if isinstance(message, PerceivedMessage):
            if not keep:
                self._resolve(message.reply, None)
                return
            task = asyncio.create_task(self._admit_inbound(message))
            self._intake_tasks.add(task)
            task.add_done_callback(self._intake_tasks.discard)
            return
        role = self._roles.get(self.id)
        if role is not None and role.start_mode is StartMode.OFF:
            return
        if not keep:
            return
        if activate and not message.activate:
            message = replace(message, activate=True)
        self.inbox.append(message)
        if not message.activate:
            return
        if self.state is ActivationState.IDLE:
            self.activate()
        else:
            self.supersede("superseded")

    def _running_precommit(self) -> bool:
        return self.turn.precommit()

    @staticmethod
    def _resolve(future: asyncio.Future | None, result) -> None:
        if future is not None and not future.done():
            future.set_result(result)

    async def _admit_inbound(self, message: PerceivedMessage) -> None:
        result = None
        await self._events.emit(
            MessageReceived(
                self.id,
                message.source_id,
                message.event.kind,
                message.activate,
            )
        )
        try:
            role = self._roles.get(self.id)
            if role is not None:
                result = await self._admit(
                    role,
                    message.event,
                    message.text,
                    message.cascade_id,
                    force=message.activate,
                )
        except asyncio.CancelledError:
            self._resolve(message.reply, None)
            raise
        except Exception:
            log.exception("[%s] 输入准入异常", self.id)
        self._resolve(message.reply, result)

    async def _admit(
        self,
        role,
        event: PerceivedEvent,
        text: str,
        cascade_id: int,
        *,
        force: bool = False,
    ) -> TurnResult | None:
        direct = event.kind == EventKind.DIRECT_ADDRESS
        if text and text != event.description:
            event = replace(event, description=text)
        if not event.llm_worthy:
            await self._events.emit(
                TurnAdmitted(role.id, event, False, "not_llm_worthy")
            )
            return None
        if role.start_mode is StartMode.OFF:
            await self._events.emit(
                TurnAdmitted(role.id, event, False, "start_mode_off")
            )
            return None
        if not force and not direct and role.start_mode is not StartMode.FORCED:
            if not await self._activation_gate.gate(
                ActivationContext(role.id, event, ReadOnlyRole(role))
            ):
                await self._events.emit(
                    TurnAdmitted(role.id, event, False, "before_activate")
                )
                role.save()
                return None

        forced = role.start_mode is StartMode.FORCED
        if direct:
            intent = TurnIntent.reply(
                role.id, event.description, event.source_id or "game"
            )
            priority = PRIORITY_REPLY
            when_busy = WHEN_BUSY_WAIT
            reason = "addressed"
        else:
            intent = TurnIntent.react(event)
            priority = (
                PRIORITY_FORCED
                if forced
                else max(0, min(100, int((event.salience or 0.5) * 100)))
            )
            when_busy = WHEN_BUSY_WAIT if forced else WHEN_BUSY_DROP
            reason = "forced" if forced else "activated"
        await self._events.emit(
            TurnAdmitted(role.id, event, True, reason, priority)
        )
        steer = True
        if event.urgency == URGENCY_ABORT:
            await self._runtime.control.interrupt(
                Interrupt(self.id, "urgency_abort")
            )
            when_busy = WHEN_BUSY_WAIT
            steer = False
        elif event.urgency == URGENCY_STEER:
            when_busy = WHEN_BUSY_WAIT
        elif event.urgency == URGENCY_QUEUE:
            steer = False
        result = await self.submit(
            intent, priority, when_busy, cascade_id, steer=steer
        )
        if result is None:
            role.save()
        return result

    def supersede(self, reason: str = "superseded") -> None:
        self.bump_activation()
        if self._running_precommit():
            self.turn.request_abort(reason)
            self.turn.request_reload()
            inner = self._inner_task
            if inner is not None and not inner.done():
                inner.cancel()
            return
        self.turn.request_abort(reason)
        self.turn.cancel_current_task()
        self._scheduler.cancel_queued(self.id)
        self._wake()

    def _wake(self) -> None:
        if self._loop is None or self._loop.done():
            self._loop = asyncio.create_task(self._activation_loop())

    async def _activation_loop(self) -> None:
        try:
            role = self._roles.get(self.id)
            if role is not None and role.start_mode is StartMode.OFF:
                self.take_inbox()
                self.mark_idle()
                return
            while self.enabled and self.inbox_has_activation:
                if self._running_precommit():
                    return
                messages = self.consume_inbox(self._runtime.inbox_policy)
                if not messages:
                    break
                intent = self._merge_intent(messages)
                await self._events.emit(
                    InboxConsumed(self.id, len(messages), intent.kind)
                )
                cascade_id = messages[-1].cascade_id
                await self._schedule(
                    intent,
                    PRIORITY_PROPAGATED,
                    WHEN_BUSY_WAIT,
                    cascade_id,
                    propagated=True,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("[%s] 激活循环异常", self.id)
        finally:
            self._loop = None
            if not self.inbox_has_activation:
                self.mark_idle()

    def _merge_intent(self, messages: list[GraphMessage]) -> TurnIntent:
        text = "\n".join(
            f"{m.source_id if m.visible else '有人'}对你说：{m.text}"
            for m in messages
        )
        trigger = PerceivedEvent(
            role_id=self.id,
            kind=EventKind.HEARD_SPEECH,
            description=text,
            source_id="",
        )
        return TurnIntent(kind=REACT, trigger=trigger)

    # -- 显式回合 --------------------------------------------------------
    async def submit(
        self,
        intent: TurnIntent,
        priority: int,
        when_busy: str = WHEN_BUSY_WAIT,
        cascade_id: int = 0,
        *,
        activation: int | None = None,
        steer: bool = True,
    ) -> TurnResult | None:
        role = self._roles.get(self.id)
        if role is not None and role.start_mode is StartMode.OFF:
            return None
        busy = self.state is not ActivationState.IDLE
        turn_id = self.current_token.turn_id if self.current_token else ""
        if (
            busy
            and when_busy == WHEN_BUSY_WAIT
            and steer
            and self._running_precommit()
        ):
            future = asyncio.get_running_loop().create_future()
            self._steer_intents.append(intent)
            self._steer_cascade = cascade_id
            self._steer_futures.append(future)
            await self._events.emit(TurnSteered(self.id, turn_id, "steered"))
            self.supersede("steered")
            return await future
        starts_new_attempt = not busy or when_busy == WHEN_BUSY_WAIT
        if busy and when_busy == WHEN_BUSY_WAIT and steer:
            await self._events.emit(TurnSteered(self.id, turn_id, "steered"))
            self.supersede("steered")
        if starts_new_attempt:
            if not busy:
                self.bump_activation()
            self.state = ActivationState.QUEUED
        result = await self._schedule(
            intent, priority, when_busy, cascade_id, activation=activation
        )
        if result is None and starts_new_attempt:
            self.finish_turn()
        return result

    async def _schedule(
        self,
        intent: TurnIntent,
        priority: int,
        when_busy: str,
        cascade_id: int,
        *,
        activation: int | None = None,
        propagated: bool = False,
    ) -> TurnResult | None:
        return await self._runtime.schedule_turn(
            self,
            intent,
            priority,
            when_busy,
            cascade_id,
            activation=activation,
            propagated=propagated,
        )

    def _can_reload(self) -> bool:
        return self._running_precommit() and (
            self.inbox_has_activation or bool(self._steer_intents)
        )

    def _reload_request(self, request: "TurnRequest") -> "TurnRequest":
        if self._steer_intents:
            intent = self._merge_steer_intents(self._steer_intents)
            self._steer_intents = []
            cascade_id = self._steer_cascade
        else:
            messages = self.consume_inbox(self._runtime.inbox_policy)
            intent = self._merge_intent(messages)
            cascade_id = messages[-1].cascade_id if messages else request.cascade_id
        token = self._runtime.next_token(self.id, cascade_id)
        return TurnRequest(
            role_id=self.id,
            intent=intent,
            token=token,
            priority=request.priority,
            when_busy=WHEN_BUSY_WAIT,
            queue_policy=self._queue_policy,
            cascade_id=cascade_id,
            propagated=request.propagated,
        )

    def _merge_steer_intents(self, intents: list[TurnIntent]) -> TurnIntent:
        """合并同回合内累积的多条 steer 意图，保证每条输入都不丢失。"""
        if len(intents) == 1:
            return intents[0]
        texts: list[str] = []
        sources: list[str] = []
        all_reply = True
        for intent in intents:
            if intent.kind != REPLY:
                all_reply = False
            trigger = intent.trigger
            texts.append(trigger.description if trigger else (intent.goal or ""))
            if trigger and trigger.source_id:
                sources.append(trigger.source_id)
        combined = "\n".join(t for t in texts if t)
        source = sources[0] if sources else "game"
        if all_reply:
            return TurnIntent.reply(self.id, combined, source)
        trigger = PerceivedEvent(
            role_id=self.id,
            kind=EventKind.HEARD_SPEECH,
            description=combined,
            source_id=source,
        )
        return TurnIntent(kind=REACT, trigger=trigger)

    def _resolve_steer(self, result: TurnResult | None) -> None:
        futures = self._steer_futures
        self._steer_futures = []
        self._steer_intents = []
        for future in futures:
            self._resolve(future, result)

    # -- 执行器 ----------------------------------------------------------
    async def run(self, request: "TurnRequest") -> TurnResult | None:
        self.turn.current_task = asyncio.current_task()
        completed = False
        result: TurnResult | None = None
        try:
            while True:
                self.turn.current_token = request.token
                self.turn.clear_reload()
                self.turn.reset_abort()
                inner = asyncio.create_task(self._runner.execute(request))
                self._inner_task = inner
                try:
                    result = await inner
                    completed = True
                    return result
                except asyncio.CancelledError:
                    if self.turn.consume_reload() and self._can_reload():
                        request = self._reload_request(request)
                        await self._events.emit(
                            TurnReloaded(self.id, request.token.turn_id)
                        )
                        continue
                    if not inner.done():
                        inner.cancel()
                    raise
                except TurnAbortedError:
                    if self.turn.consume_reload() and self._can_reload():
                        request = self._reload_request(request)
                        await self._events.emit(
                            TurnReloaded(self.id, request.token.turn_id)
                        )
                        continue
                    raise
                finally:
                    self._inner_task = None
        finally:
            self.turn.current_task = None
            self.turn.current_token = None
            self.turn.clear_cancel_request()
            self.turn.clear_reload()
            self.turn.reset_abort()
            self._resolve_steer(result if completed else None)
            if not completed and self.state is not ActivationState.IDLE:
                self.finish_turn()

    def finish_turn(self) -> None:
        if self.inbox_has_activation:
            self.state = ActivationState.QUEUED
            self._wake()
        else:
            self.mark_idle()

    def apply_effect(self, effect: InternalEffect) -> tuple[bool, str]:
        role = self._roles.get(self.id)
        if role is None:
            return False, "unknown_target"
        ok, reason = role.apply_effect(effect)
        if ok:
            role.save()
        return ok, reason

    def apply_patch(self, event) -> tuple[str, ...]:
        role = self._roles.get(self.id)
        if role is None:
            return ()
        applied = role.patch_card(event.card or {})
        self._queue_policy = QueuePolicy.from_dict(role.card.queue_config)
        self._scheduler.update_queue_policy(self.id, self._queue_policy)
        role.save()
        return applied

    @property
    def busy(self) -> bool:
        return (
            self._loop is not None and not self._loop.done()
        ) or any(not task.done() for task in self._intake_tasks)

    async def wait_idle(self) -> None:
        pending = [
            task
            for task in (self._loop, *self._intake_tasks)
            if task is not None and not task.done()
        ]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
