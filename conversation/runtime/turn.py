"""一个已叫号的回合：step 容器与执行状态的唯一所有者。

RoleRuntime 负责准入、排队与下一张票；Turn 把一次叫号拆成多个 step（每次
模型响应一个），每个 step 走 READY → COMMITTING → DELIVERING，然后执行该步
的 tool_calls，或结束并 SETTLING。它在叫号后创建，在 settle 后把控制权交回
RoleRuntime；不访问调度器，也不决定谁可以开工。

取消权限按当前 step 的 phase 决定：本步提交点之前可中止；COMMITTING 之后
本步不可撤回，只能发补偿事实。已提交 step 不会因后续 step 失败而回滚；已流
出的当前台词在中止时作为只含 say 的部分 step 提交。Turn 内声明的 effect 只
发送、不等待目标回合，避免自锁。
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from conversation.actions import Say
from conversation.role.types import (
    AgentTurnOutcome,
    ContextBlock,
    HistoryEntry,
    HistoryObservation,
    RolePatch,
    RoleUpdate,
    RoleWriter,
    ToolExchange,
    TrustLevel,
    TurnAbortedError,
    TurnPhase,
    TurnProduct,
    TurnToken,
    to_jsonable,
)
from conversation.types import (
    GameResponse,
    PreparedTurn,
    RuntimeResolution,
    TurnOutput,
    TurnResult,
)
from conversation.turn_events import (
    CompensationNeeded,
    HistoryCommitted,
    PartialTurnCommitted,
    ResponseParsed,
    TurnAborted,
    TurnCompleted,
    TurnMetrics,
    TurnSettled,
)

if TYPE_CHECKING:
    from conversation.runtime.role_runtime import RoleRuntime
    from conversation.types import AdmissionTicket

log = logging.getLogger(__name__)


class _ProcessingBudget:
    """按系统处理时间计费的回合预算；模型等待阶段暂停计时。

    轮询相位而不是包裹整个 `_generate`，这样 provider 慢等待与本地提交/交付
    慢处理会得到不同原因。终态记录落地后自动停止，避免把完成记账误判为
    处理超时；超时只取消尚未写终态的回合任务。
    """

    _TICK_SECONDS = 0.02

    def __init__(self, turn: "Turn", timeout_seconds: float) -> None:
        """绑定所属回合与处理预算。"""
        self._turn = turn
        self._timeout_seconds = timeout_seconds
        self._spent = 0.0
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        """启动监听任务；零预算立即触发一次处理超时。"""
        if self._timeout_seconds <= 0:
            self._task = asyncio.create_task(self._expire())
            return
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        """停止监听并等待任务退出。"""
        task = self._task
        if task is None:
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def _run(self) -> None:
        """按 tick 累积非模型阶段耗时，超预算后取消回合任务。"""
        loop = asyncio.get_running_loop()
        last = loop.time()
        while True:
            await asyncio.sleep(self._TICK_SECONDS)
            if self._turn._terminal_written:
                return
            now = loop.time()
            elapsed = now - last
            last = now
            if self._turn.phase is TurnPhase.REQUESTING_LLM:
                continue
            self._spent += elapsed
            if self._spent >= self._timeout_seconds:
                self._expire_turn()
                return

    async def _expire(self) -> None:
        """零预算：在任务开始运行后立即触发处理超时。"""
        await asyncio.sleep(0)
        if not self._turn._terminal_written:
            self._expire_turn()

    def _expire_turn(self) -> None:
        """标记处理超时并取消当前回合任务；终态已写则不再中止。"""
        if self._turn._terminal_written:
            return
        self._turn._request_abort("processing_timeout")
        task = self._turn._task
        if task is not None and not task.done():
            task.cancel()


class Turn:
    """一个已获调度许可的回合，拥有 step 序列、中止、提交与 settle 状态。

    RoleRuntime 只负责准入；Turn 在叫号后让 RoleAgent 逐个生成 step，每步独立
    precommit/提交/交付，再执行工具或结束。当前 step 提交前可取消；已提交 step
    不回滚；settle 完成后才归还角色槽位。
    """

    def __init__(
        self, role_runtime: "RoleRuntime", ticket: "AdmissionTicket"
    ) -> None:
        """绑定准入账本与已批准的取餐票。"""
        self._role_runtime = role_runtime
        self.ticket = ticket
        self.token = ticket.token
        self._processing_timeout_seconds = (
            role_runtime.runtime.processing_timeout_seconds
        )
        self._processing_budget = (
            _ProcessingBudget(self, self._processing_timeout_seconds)
            if self._processing_timeout_seconds is not None
            else None
        )
        self._phase = TurnPhase.IDLE
        self._abort_requested = False
        self._abort_reason = "aborted"
        self.knowledge_upto = 0
        self.built_version: tuple = ()
        self._committed = False
        self._terminal_written = False
        self._pending_compensation: dict[str, Any] | None = None
        self._steps: list[TurnResult] = []
        self._tool_exchanges: list[tuple[int, ToolExchange]] = []
        self._streamed_say = ""
        self._stream_committed = False
        self.result: TurnResult | None = None
        self.settled: asyncio.Future = asyncio.get_running_loop().create_future()
        self._task: asyncio.Task | None = None

    @property
    def role_id(self) -> str:
        """角色 id。"""
        return self._role_runtime.id

    @property
    def phase(self) -> TurnPhase:
        """当前回合相位。"""
        return self._phase

    @property
    def current_token(self) -> TurnToken:
        """当前回合令牌。"""
        return self.token

    @property
    def committed(self) -> bool:
        """历史是否已提交；提交后不可撤回，中断只能发补偿事实。"""
        return self._committed

    def advance_phase(self, phase: TurnPhase) -> None:
        """上报本回合的观测相位（AgentTurnHost）。"""
        self._phase = phase

    def raise_if_aborted(self) -> None:
        """若回合已中止则抛出协作中止异常（AgentTurnHost）。"""
        if self._abort_requested:
            reason = self._abort_reason
            self._reset_abort()
            raise TurnAbortedError(
                "角色节点的回合被中止", reason=reason, phase=self._phase
            )

    def _request_abort(self, reason: str = "aborted") -> None:
        """记录中止请求与原因。"""
        self._abort_requested = True
        self._abort_reason = reason

    def _reset_abort(self) -> None:
        """清除中止请求。"""
        self._abort_requested = False
        self._abort_reason = "aborted"

    def _is_precommit(self) -> bool:
        """当前是否仍在提交点之前。"""
        return self._phase in (
            TurnPhase.IDLE,
            TurnPhase.BUILDING_CONTEXT,
            TurnPhase.REQUESTING_LLM,
            TurnPhase.PARSING,
            TurnPhase.READY,
        )

    def refresh_trigger(self) -> dict:
        """返回重新读取游戏视图后的触发载荷（AgentTurnHost）。"""
        raw = self._role_runtime._trigger_for(self.ticket.trigger)
        return self._role_runtime.runtime.enrich_trigger(self.role_id, raw)

    def state_version(self) -> tuple:
        """返回上下文版本（历史水位、游戏视图版本）。"""
        view = self._role_runtime.roles.view(self.role_id)
        last_seq = view.last_seq if view is not None else 0
        return (
            last_seq,
            self._role_runtime.runtime.game_view_revision(self.role_id),
        )

    def raise_if_token_invalid(self, token: TurnToken) -> None:
        """若令牌已被新激活取代则抛出失效异常（AgentTurnHost）。"""
        if token.generation != self._role_runtime.generation:
            raise TurnAbortedError(
                "角色节点的回合已被更新的触发取代",
                reason="superseded",
                phase=self.phase,
            )
        self.raise_if_aborted()

    async def say_delta(self, text: str) -> None:
        """投影提交前的台词增量；实际流出由输出层能力与闸门决定。"""
        if not text:
            return
        streamed = await (
            self._role_runtime.runtime._output_gateway.stream_say(
                self.token, text
            )
        )
        if streamed:
            self._streamed_say += text

    def record_tool_exchange(self, exchange: ToolExchange) -> None:
        """登记一次工具交换，归属当前已提交 step；回合收尾时统一写入历史。"""
        self._tool_exchanges.append((max(0, len(self._steps) - 1), exchange))

    async def execute(self) -> TurnResult | None:
        """执行本回合，并在 settle 后返回结果；异常统一落为中止或补偿事实。"""
        self._task = asyncio.create_task(self._run())
        try:
            self.result = await self._task
            return self.result
        except asyncio.CancelledError:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            reason = (
                self._abort_reason
                if self._abort_requested
                else "canceled"
            )
            if self._committed and reason == "canceled":
                reason = "canceled_postcommit"
            await self._finish_interrupted(reason)
            raise
        except TurnAbortedError as exc:
            await self._finish_interrupted(exc.reason, exc.phase)
            return None
        except Exception as exc:
            log.exception("[%s] 回合异常", self.role_id)
            try:
                self._role_runtime.runtime._append_record(
                    "runtime_error",
                    {
                        "role_id": self.role_id,
                        "turn_id": self.token.turn_id,
                        "reason": "error",
                        "error": str(exc),
                    },
                )
            except Exception:
                log.exception("[%s] 运行时错误记录失败", self.role_id)
            await self._finish_interrupted("error")
            return None
        finally:
            await self._close_say_stream()
            if not self._terminal_written:
                if self._phase != TurnPhase.ABORTED:
                    self._phase = TurnPhase.ABORTED
                await self._emit_aborted("unsettled")
            completed = self._phase == TurnPhase.COMPLETED
            if not completed and self._phase != TurnPhase.ABORTED:
                self._phase = TurnPhase.ABORTED
            if completed:
                self._phase = TurnPhase.SETTLING
            await self._emit_settled()
            if completed:
                self._phase = TurnPhase.COMPLETED
            if not self.settled.done():
                self.settled.set_result(self.result)

    def cancel(self, reason: str = "canceled") -> str:
        """按 phase 取消；返回 canceled / too_late。"""
        if not self._is_precommit():
            return "too_late"
        self._request_abort(reason)
        if self._task is not None and not self._task.done():
            self._task.cancel()
        return "canceled"

    async def _finish_interrupted(
        self, reason: str, phase: TurnPhase | None = None
    ) -> None:
        """回合被打断：保留已提交 step 与已说台词，写唯一中止事实。"""
        if self._terminal_written:
            return
        step_index = len(self._steps)
        await self._flush_tool_exchanges()
        try:
            await self._commit_spoken_partial(
                reason, step_index, self.knowledge_upto
            )
        except Exception:
            log.exception("[%s] 中断台词提交失败", self.role_id)
        await self._emit_aborted(reason, phase)

    async def _run(self) -> TurnResult | None:
        """编排一回合：生成 → 提交 → 交付；各相位 helper 可被 extension 覆盖。"""
        node = self._role_runtime
        if not node.roles.has(node.id):
            raise TurnAbortedError("角色不存在", reason="missing_role")
        token = self.token
        self.raise_if_token_invalid(token)
        start_view = node.roles.view(node.id)
        start_seq = start_view.last_seq if start_view is not None else 0
        node.runtime._append_record(
            "turn_started",
            {
                "role_id": self.role_id,
                "turn_id": token.turn_id,
                "turn_seq": token.turn_seq,
                "generation": token.generation,
                "trace_id": token.trace_id,
                "trigger": self.ticket.trigger,
                "observation_seq": self.ticket.observation_seq,
                "required": self.ticket.required,
                "preempt": self.ticket.trigger.preempt,
                "idempotency_key": self.ticket.trigger.idempotency_key,
                "origin_turn_id": self.ticket.meta.get("origin_turn_id", ""),
                "meta": dict(self.ticket.meta),
                "context": {
                    "last_seq": start_seq,
                    "game_view_revision": node.runtime.game_view_revision(
                        self.role_id
                    ),
                },
            },
        )
        turn_start = time.perf_counter()
        budget = self._processing_budget
        if budget is not None:
            budget.start()
        try:
            await node.runtime.plugins.wait_before_next_turn()
            outcome = await self._generate(node, token)
            return await self._finish_turn(node, outcome, turn_start)
        finally:
            if budget is not None:
                await budget.stop()

    async def _generate(
        self, node: "RoleRuntime", token: TurnToken
    ) -> AgentTurnOutcome:
        """BUILD + 模型生成 + 逐 step 提交；返回回合级汇总。"""
        trigger = node.runtime.enrich_trigger(
            node.id, node._trigger_for(self.ticket.trigger)
        )
        view = node.roles.view(node.id)
        self.knowledge_upto = view.last_seq if view is not None else 0
        outcome = await node.roles.run_turn(
            node.id,
            trigger,
            token,
            self,
            self.ticket.trigger.message_role,
            history_exclude_seq=self.ticket.observation_seq,
            say_stream=self if node.runtime._stream_say else None,
        )
        self.raise_if_token_invalid(token)
        if outcome.knowledge_upto:
            self.knowledge_upto = max(
                self.knowledge_upto, outcome.knowledge_upto
            )
        else:
            latest = node.roles.view(node.id)
            if latest is not None:
                self.knowledge_upto = max(
                    self.knowledge_upto, latest.last_seq
                )
        self.built_version = tuple(outcome.context_version)
        context_version = self.built_version or (
            self.knowledge_upto,
            node.runtime.game_view_revision(self.role_id),
        )
        node.runtime._append_record(
            "turn_built",
            {
                "role_id": self.role_id,
                "turn_id": token.turn_id,
                "trace_id": token.trace_id,
                "knowledge_upto": self.knowledge_upto,
                "context": {
                    "last_seq": self.knowledge_upto,
                    "game_view_revision": (
                        context_version[1]
                        if len(context_version) > 1
                        else 0
                    ),
                },
            },
        )
        return outcome

    async def commit_step(
        self,
        product: TurnProduct,
        *,
        blocks: tuple[ContextBlock, ...] | list[ContextBlock],
        context_version: tuple,
        knowledge_upto: int = 0,
        metrics: dict[str, Any] | None = None,
        has_tools: bool = False,
    ) -> bool:
        """提交并交付一个 step；返回 False 表示该步因世界视图过期而停下。"""
        node = self._role_runtime
        token = self.token
        self.raise_if_token_invalid(token)
        await self._flush_tool_exchanges()
        step_index = len(self._steps)
        step_metrics = copy.deepcopy(metrics or {})
        usage = step_metrics.get("usage")
        if isinstance(usage, dict) and usage:
            # 逐步落账：即使本步随后被拒绝或回合中断，已消耗的用量也不丢。
            normalized = node.runtime.record_usage(
                node.id,
                token.turn_id,
                usage,
                step=step_index,
                model=str(step_metrics.get("model", "")),
                trace_id=token.trace_id,
            )
            step_metrics["usage"] = {
                **usage,
                "cost": normalized["cost"],
                "model": normalized["model"],
                "trace_id": normalized["trace_id"],
            }
        prepared = PreparedTurn(
            role_id=node.id,
            token=token,
            ticket=self.ticket,
            product=product,
            blocks=tuple(blocks),
            metrics=step_metrics,
        )
        prepared = await node._precommit_policy.review(prepared)
        if prepared is None:
            await self._commit_spoken_partial(
                "precommit_rejected",
                step_index,
                knowledge_upto,
                metrics=step_metrics,
            )
            raise TurnAbortedError(
                "提交前策略拒绝回合",
                reason="precommit_rejected",
                phase=TurnPhase.READY,
            )
        if (
            prepared.role_id != node.id
            or prepared.token is not token
            or prepared.ticket is not self.ticket
        ):
            raise TurnAbortedError(
                "提交前策略改写了回合身份",
                reason="precommit_identity_changed",
                phase=TurnPhase.READY,
            )
        self.raise_if_token_invalid(token)
        prepared = replace(
            prepared,
            product=_stamp_history_product(
                prepared.product, node.id, token.turn_id, step_index
            ),
        )
        node.runtime._append_record(
            "turn_prepared",
            {
                "role_id": self.role_id,
                "turn_id": token.turn_id,
                "step": step_index,
                "product": prepared.product,
                "metrics": prepared.metrics,
            },
        )
        try:
            resolved = node.runtime.resolve_turn_product(prepared.product)
        except Exception as exc:
            await self._commit_spoken_partial(
                "runtime_product_invalid",
                step_index,
                knowledge_upto,
                metrics=step_metrics,
            )
            raise TurnAbortedError(
                "Runtime 回合命令解析失败",
                reason="runtime_product_invalid",
                phase=TurnPhase.READY,
            ) from exc
        await node.events.emit(
            ResponseParsed(
                role_id=node.id,
                turn_id=token.turn_id,
                response=resolved.response,
                effects=resolved.effects,
                step_index=step_index,
                has_tools=has_tools,
            )
        )
        self.raise_if_token_invalid(token)
        has_revision = len(context_version) > 1
        if (
            has_revision
            and node.runtime.game_view_revision(self.role_id)
            != context_version[1]
        ):
            await self._commit_spoken_partial(
                "stale_game_view",
                step_index,
                knowledge_upto,
                metrics=step_metrics,
            )
            return False
        self._phase = TurnPhase.COMMITTING
        try:
            patch = node.roles.apply(
                node.id,
                prepared.product.role_patch,
                writer=RoleWriter.PLUGIN,
            )
        except Exception as exc:
            raise TurnAbortedError(
                "角色补丁提交失败",
                reason="commit_failed",
                phase=TurnPhase.COMMITTING,
            ) from exc
        self._stream_committed = True
        self._committed = True
        self._pending_compensation = {
            "step": step_index,
            "say": resolved.response.say,
            "streamed_say": self._streamed_say,
            "actions": copy.deepcopy(resolved.response.actions),
        }
        node.runtime._append_record(
            "role_patch_committed",
            {
                "role_id": self.role_id,
                "turn_id": token.turn_id,
                "step": step_index,
                "patch": patch,
            },
        )
        committed = HistoryCommitted(
            role_id=node.id,
            turn_id=token.turn_id,
            patch=patch,
            trigger=copy.deepcopy(self.ticket.trigger),
            knowledge_upto=max(self.knowledge_upto, knowledge_upto),
            step_index=step_index,
        )
        await node.events.emit(committed)
        try:
            await node._after_commit(committed)
        except Exception:
            log.exception("[%s] after_commit 扩展钩子失败（已隔离）", node.id)
        self.knowledge_upto = max(self.knowledge_upto, knowledge_upto)
        await self._deliver_step(
            node, token, step_index, prepared, resolved, knowledge_upto
        )
        # 下一步仍处于提交点之前；取消可作用于工具执行与下一轮请求。
        self._phase = TurnPhase.REQUESTING_LLM
        return True

    async def _close_say_stream(self) -> None:
        """结束本步流式状态并清空已投影台词前缀。"""
        await self._role_runtime.runtime._output_gateway.end_stream(
            self.token
        )
        self._streamed_say = ""
        self._stream_committed = False

    def _match_streamed(self, say: str | None) -> bool:
        """完整台词是否与已流前缀一致；一致时最终交付去重。"""
        return bool(self._streamed_say) and say == self._streamed_say

    async def _deliver_step(
        self,
        node: "RoleRuntime",
        token: TurnToken,
        step_index: int,
        prepared: PreparedTurn,
        resolved: RuntimeResolution,
        knowledge_upto: int,
    ) -> TurnResult:
        """发送本步效果、交付本步输出并记录 step 结果。"""
        self._phase = TurnPhase.DELIVERING
        delivered = []
        dropped = 0
        for proposed in resolved.effects:
            effect = replace(
                proposed,
                source_id=node.id,
                meta={
                    **proposed.meta,
                    "origin_turn_id": token.turn_id,
                    "origin_step": step_index,
                    "trace_id": token.trace_id,
                },
            )
            receipt = await node.post_effect(effect)
            if receipt is None:
                delivered.append(effect)
            else:
                dropped += 1
        metrics = {
            **copy.deepcopy(prepared.metrics),
            "effect_count": len(delivered),
            "effect_attempted": len(resolved.effects),
            "effect_dropped": dropped,
        }
        result = TurnResult(
            role_id=node.id,
            response=resolved.response,
            executed=[],
            blocks=list(prepared.blocks),
            spoke=False,
            metrics=metrics,
            turn_id=token.turn_id,
            turn_seq=token.turn_seq,
            effects=delivered,
            knowledge_upto=max(self.knowledge_upto, knowledge_upto),
            step_index=step_index,
        )
        self._steps.append(result)
        await self._dispatch_result(
            node,
            token,
            result,
            self._match_streamed(resolved.response.say),
        )
        self._record_self_observations(node, token, step_index, result, delivered)
        return result

    async def _dispatch_result(
        self,
        node: "RoleRuntime",
        token: TurnToken,
        result: TurnResult,
        say_already_streamed: bool,
    ) -> None:
        """交付一个已提交 step，并结束本步台词流。"""
        await node.runtime._output_gateway.dispatch(
            TurnOutput(
                token,
                result,
                say_already_streamed=say_already_streamed,
                streamed_say=self._streamed_say,
            )
        )
        self._pending_compensation = None
        result.spoke = any(
            isinstance(action, Say) for action in result.executed
        )
        await self._close_say_stream()

    def _record_self_observations(
        self,
        node: "RoleRuntime",
        token: TurnToken,
        step_index: int,
        result: TurnResult,
        delivered: list,
    ) -> None:
        """把本步执行的动作与发出的效果写成自身观察。

        台词已由路由写入历史；动作与效果同样属于角色自己做过的事，默认留下
        relation=self 痕迹，下一回合上下文才记得。只写实际执行/受理的部分。
        """
        if not node.roles.has(self.role_id):
            return
        for index, action in enumerate(result.executed):
            if isinstance(action, Say):
                continue
            node.record_observation(
                HistoryObservation(
                    event_kind="action",
                    content=to_jsonable(action),
                    relation="self",
                    source_id=self.role_id,
                    source_kind="role",
                    trust=TrustLevel.SYSTEM,
                    identified=True,
                    turn_id=token.turn_id,
                    step=step_index,
                    event_id=(
                        f"{token.turn_id}:step:{step_index}:action:{index}"
                    ),
                )
            )
        for index, effect in enumerate(delivered):
            node.record_observation(
                HistoryObservation(
                    event_kind="action",
                    content={
                        "text": f"向 {effect.target_id} 发送 {effect.kind}",
                        "effect": to_jsonable(effect),
                    },
                    relation="self",
                    source_id=self.role_id,
                    source_kind="role",
                    trust=TrustLevel.SYSTEM,
                    identified=True,
                    turn_id=token.turn_id,
                    step=step_index,
                    event_id=(
                        f"{token.turn_id}:step:{step_index}:effect:{index}"
                    ),
                )
            )

    async def _flush_tool_exchanges(self) -> None:
        """把已缓冲的工具交换写入角色历史，按 step 交错在台词之间。

        工具结果回合内只活在 transcript，跨回合会失忆；这里作为 tool_result
        历史条目落盘。下一步提交前先 flush 上一步的工具，收尾/中断再 flush
        剩余，保证历史时间顺序。只读工具无世界副作用，进程崩溃丢失后由重开
        回合重新执行。
        """
        if not self._tool_exchanges:
            return
        node = self._role_runtime
        if not node.roles.has(self.role_id):
            self._tool_exchanges = []
            return
        exchanges = self._tool_exchanges
        self._tool_exchanges = []
        token = self.token
        entries = []
        for step, exchange in exchanges:
            call, result = exchange.call, exchange.result
            body = result.content if result.ok else {"error": result.error}
            text = (
                f"{call.name} → "
                + json.dumps(
                    to_jsonable(body), ensure_ascii=False, sort_keys=True,
                    default=str,
                )
            )
            entries.append(
                HistoryEntry(
                    "tool_result",
                    {
                        "text": text,
                        "tool": call.name,
                        "call_id": call.call_id,
                        "ok": result.ok,
                    },
                    source_id=self.role_id,
                    turn_id=token.turn_id,
                    lane="tool",
                    source_kind="role",
                    trust=TrustLevel.SYSTEM,
                    relation="self",
                    identified=True,
                    modality="system",
                    step=step,
                    event_id=(
                        f"{token.turn_id}:step:{step}:tool:{call.call_id}"
                    ),
                    renderer="tool_result",
                    render_version=1,
                )
            )
        try:
            node.roles.apply(
                self.role_id,
                RolePatch(updates=(RoleUpdate("history", tuple(entries)),)),
                writer=RoleWriter.INTERNAL,
            )
        except Exception:
            log.exception("[%s] 工具交换历史提交失败", self.role_id)

    async def _commit_spoken_partial(
        self,
        reason: str,
        step_index: int,
        knowledge_upto: int,
        *,
        metrics: dict[str, Any] | None = None,
    ) -> bool:
        """把本步已经流出的台词作为只含 say 的部分 step 提交。"""
        node = self._role_runtime
        token = self.token
        if self._stream_committed:
            return False
        say = self._streamed_say
        if not say:
            return False
        entry = HistoryEntry(
            "speech",
            {"text": say},
            source_id=self.role_id,
            turn_id=token.turn_id,
            lane="assistant",
            source_kind="role",
            trust=TrustLevel.SYSTEM,
            relation="self",
            identified=True,
            modality="auditory",
            step=step_index,
            event_id=f"{token.turn_id}:step:{step_index}:say",
            renderer="self_speech",
            render_version=1,
        )
        try:
            patch = node.roles.apply(
                self.role_id,
                RolePatch.history_append(entry),
                writer=RoleWriter.INTERNAL,
            )
        except Exception:
            log.exception("[%s] 部分 step 台词提交失败", self.role_id)
            return False
        self._stream_committed = True
        self._pending_compensation = {
            "step": step_index,
            "say": say,
            "streamed_say": say,
            "actions": [],
            "partial": reason,
        }
        node.runtime._append_record(
            "turn_partial",
            {
                "role_id": self.role_id,
                "turn_id": token.turn_id,
                "step": step_index,
                "reason": reason,
                "say": say,
                "patch": patch,
            },
        )
        node.runtime._append_record(
            "role_patch_committed",
            {
                "role_id": self.role_id,
                "turn_id": token.turn_id,
                "step": step_index,
                "partial": reason,
                "patch": patch,
            },
        )
        committed = HistoryCommitted(
            role_id=node.id,
            turn_id=token.turn_id,
            patch=patch,
            trigger=copy.deepcopy(self.ticket.trigger),
            knowledge_upto=max(self.knowledge_upto, knowledge_upto),
            step_index=step_index,
            partial=reason,
        )
        await node.events.emit(committed)
        self._committed = True
        self.knowledge_upto = max(self.knowledge_upto, knowledge_upto)
        result = TurnResult(
            role_id=node.id,
            response=GameResponse(say=say, actions=[]),
            executed=[],
            blocks=[],
            spoke=True,
            metrics={
                **copy.deepcopy(metrics or {}),
                "partial": reason,
            },
            turn_id=token.turn_id,
            turn_seq=token.turn_seq,
            effects=[],
            knowledge_upto=self.knowledge_upto,
            step_index=step_index,
        )
        self._steps.append(result)
        await self._dispatch_result(
            node, token, result, self._match_streamed(say)
        )
        await node.events.emit(
            PartialTurnCommitted(
                role_id=node.id,
                turn_id=token.turn_id,
                say=say,
                reason=reason,
                patch=patch,
            )
        )
        return True

    async def _finish_turn(
        self,
        node: "RoleRuntime",
        outcome: AgentTurnOutcome,
        turn_start: float,
    ) -> TurnResult:
        """汇总全部 step，发布唯一 turn_completed 与指标。"""
        await self._flush_tool_exchanges()
        token = self.token
        steps = tuple(self._steps)
        final = steps[-1] if steps else None
        metrics = dict(outcome.metrics)
        metrics["steps"] = len(steps)
        metrics["trace_id"] = token.trace_id
        for name in ("effect_count", "effect_attempted", "effect_dropped"):
            metrics[name] = sum(
                int(step.metrics.get(name, 0)) for step in steps
            )
        metrics["total_ms"] = round(
            (time.perf_counter() - turn_start) * 1000, 2
        )
        result = TurnResult(
            role_id=node.id,
            turn_id=token.turn_id,
            turn_seq=token.turn_seq,
            response=(
                final.response
                if final is not None
                else GameResponse(say=None, actions=[])
            ),
            executed=[
                action for step in steps for action in step.executed
            ],
            blocks=(
                list(final.blocks) if final is not None else []
            ),
            spoke=any(step.spoke for step in steps),
            metrics=metrics,
            effects=[
                effect for step in steps for effect in step.effects
            ],
            knowledge_upto=self.knowledge_upto,
            step_index=(
                final.step_index if final is not None else 0
            ),
            steps=steps,
        )
        record = node.runtime._append_record(
            "turn_completed",
            {
                "role_id": node.id,
                "turn_id": token.turn_id,
                "trace_id": token.trace_id,
                "result": _persisted_turn_result(result),
            },
        )
        self._terminal_written = True
        self._snapshot_terminal(record, "turn_completed")
        await node.events.emit(
            TurnCompleted(
                role_id=node.id,
                result=result,
                trigger=self.ticket.trigger,
            )
        )
        self._phase = TurnPhase.COMPLETED
        self._reset_abort()
        await node.events.emit(
            TurnMetrics(
                role_id=node.id,
                timings_ms=metrics,
                prompt_chars=metrics.get("prompt_chars", 0),
                block_count=metrics.get("block_count", 0),
                usage=metrics.get("usage", {}),
                spoke=result.spoke,
                turn_id=token.turn_id,
            )
        )
        return result

    async def _emit_aborted(
        self, reason: str, phase: TurnPhase | None = None
    ) -> None:
        """记录并发出唯一的中止事实。"""
        if self._terminal_written:
            return
        self._terminal_written = True
        record = self._role_runtime.runtime._append_record(
            "turn_aborted",
            {
                "role_id": self.role_id,
                "turn_id": self.token.turn_id,
                "trace_id": self.token.trace_id,
                "phase": (phase or self._phase).value,
                "reason": reason,
                "steps_committed": len(self._steps),
                "steps": [
                    _persisted_turn_result(step) for step in self._steps
                ],
            },
        )
        self._snapshot_terminal(record, "turn_aborted")
        await self._role_runtime.events.emit(
            TurnAborted(
                role_id=self.role_id,
                turn_id=self.token.turn_id,
                phase=phase or self._phase,
                reason=reason,
                steps_committed=len(self._steps),
            )
        )
        pending = self._pending_compensation
        if pending is not None:
            await self._role_runtime.events.emit(
                CompensationNeeded(
                    role_id=self.role_id,
                    turn_id=self.token.turn_id,
                    kind="committed_step_undelivered",
                    reason=reason,
                    payload=pending,
                )
            )

    def _snapshot_terminal(self, record: object, kind: str) -> None:
        """终态记录落地后写一条派生检查点。"""
        seq = getattr(record, "seq", None)
        if not isinstance(seq, int):
            return
        self._role_runtime._write_terminal_snapshot(
            self.token.turn_id, kind, seq
        )

    async def _emit_settled(self) -> None:
        """发出 settle 事实；此后 RoleRuntime 才能放行下一张票。"""
        await self._role_runtime.events.emit(
            TurnSettled(self.role_id, self.token.turn_id)
        )


def _persisted_turn_result(result: TurnResult) -> dict[str, Any]:
    """返回终态记录的 TurnResult 投影，去掉仅用于实时观测的上下文块。"""
    data = to_jsonable(result)
    if not isinstance(data, dict):
        return data
    data.pop("blocks", None)
    steps = data.get("steps")
    if isinstance(steps, list):
        for step in steps:
            if isinstance(step, dict):
                step.pop("blocks", None)
    return data


def _stamp_history_product(
    product: TurnProduct, role_id: str, turn_id: str, step: int
) -> TurnProduct:
    """给本步历史条目补齐 step/event_id/source；保留 precommit 已通过的内容。"""
    updates: list[RoleUpdate] = []
    changed = False
    for update in product.role_patch.updates:
        if update.field != "history":
            updates.append(update)
            continue
        value = update.value
        if isinstance(value, HistoryEntry):
            stamped = _stamp_history_entry(value, role_id, turn_id, step, 0)
            updates.append(RoleUpdate("history", stamped))
            changed = changed or stamped is not value
            continue
        if isinstance(value, (list, tuple)):
            stamped_items = tuple(
                _stamp_history_entry(entry, role_id, turn_id, step, index)
                for index, entry in enumerate(value)
            )
            updates.append(RoleUpdate("history", stamped_items))
            changed = changed or stamped_items != tuple(value)
            continue
        updates.append(update)
    if not changed:
        return product
    return TurnProduct(
        role_patch=RolePatch(updates=tuple(updates)),
        runtime=product.runtime,
    )


def _stamp_history_entry(
    entry: HistoryEntry,
    role_id: str,
    turn_id: str,
    step: int,
    index: int,
) -> HistoryEntry:
    """返回补齐本步元数据的条目；已有 event_id 不覆盖。"""
    event_id = entry.event_id or (
        f"{turn_id}:step:{step}:{index}:{entry.kind}"
    )
    source_id = entry.source_id
    if source_id is None and entry.relation == "self":
        source_id = role_id
    if (
        entry.step == step
        and entry.event_id == event_id
        and entry.source_id == source_id
    ):
        return entry
    return replace(
        entry,
        step=step,
        event_id=event_id,
        source_id=source_id,
    )
