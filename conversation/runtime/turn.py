"""一个已叫号的回合：执行状态的唯一所有者。

RoleRuntime 负责准入、排队与下一张票；Turn 只负责“这一回合怎么跑完”：
BUILDING_CONTEXT → REQUESTING_LLM → PARSING → READY → COMMITTING →
DELIVERING → SETTLING。它在叫号后创建，在 settle 后把控制权交回
RoleRuntime；不访问调度器，也不决定谁可以开工。

取消权限由 phase 决定：提交点之前可中止；COMMITTING 之后不可撤回，只能
发补偿事实。提交前已流出的台词在中止时按最小历史提交；provider/解析失败
则把已说部分作为正常部分回合继续提交。Turn 内声明的 effect 只发送、不等待
目标回合，避免自锁。
"""

from __future__ import annotations

import asyncio
import copy
import logging
import time
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from conversation.actions import Say
from conversation.role.types import (
    HistoryEntry,
    RolePatch,
    TurnAbortedError,
    TurnPhase,
    TurnToken,
)
from conversation.types import (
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


@dataclass
class TurnState:
    """一回合的执行态：令牌、phase 与中止标志。"""

    current_token: TurnToken | None = None
    phase: TurnPhase = TurnPhase.IDLE
    abort_requested: bool = False
    abort_reason: str = "aborted"

    def advance_phase(self, phase: TurnPhase) -> None:
        """推进观测相位。"""
        self.phase = phase

    def is_precommit(self) -> bool:
        """当前是否仍在提交点之前；已创建但未开跑也算。"""
        return self.current_token is not None and self.phase in (
            TurnPhase.IDLE,
            TurnPhase.BUILDING_CONTEXT,
            TurnPhase.REQUESTING_LLM,
            TurnPhase.PARSING,
            TurnPhase.READY,
        )

    def request_abort(self, reason: str = "aborted") -> None:
        """记录中止请求与原因。"""
        self.abort_requested = True
        self.abort_reason = reason

    def reset_abort(self) -> None:
        """清除中止请求。"""
        self.abort_requested = False
        self.abort_reason = "aborted"

    def raise_if_aborted(self) -> None:
        """若存在中止请求则抛出异常，并消费该请求。"""
        if self.abort_requested:
            reason = self.abort_reason
            self.reset_abort()
            raise TurnAbortedError(
                "角色节点的回合被中止", reason=reason, phase=self.phase
            )

    def snapshot(self) -> dict:
        """返回回合态的可观测快照。"""
        return {
            "phase": self.phase.value,
            "turn_id": (
                self.current_token.turn_id if self.current_token is not None else ""
            ),
            "abort_requested": self.abort_requested,
        }


class _SayStream:
    """提交前台词增量：累积、关闭、最终去重与中断补记。

    只在 Turn 内使用，所有流式状态集中在这里；输出层是否真正流出仍由 gateway
    决定。Turn 的提交/交付路径只通过一个协作者接触流式，不把增量细节写进主流程。
    """

    def __init__(self, turn: "Turn") -> None:
        """绑定所属回合、节点与输出网关，并清空已投影文本。"""
        self._turn = turn
        self._node = turn._role_runtime
        self._gateway = turn._role_runtime.runtime._output_gateway
        self._text = ""

    async def say_delta(self, text: str) -> None:
        """投影一段增量；只有输出层确认流出后才累积。"""
        if not text:
            return
        streamed = await self._gateway.stream_say(self._turn.token, text)
        if streamed:
            self._text += text

    async def close(self) -> None:
        """结束本回合的流式输出状态。"""
        await self._gateway.end_stream(self._turn.token)

    def matches(self, say: str | None) -> bool:
        """完整台词是否与已流文本一致；只有一致时最终交付才去重。"""
        return bool(self._text) and say == self._text

    async def commit_partial(self, reason: str) -> None:
        """把已流出的台词作为最小历史提交，不发布完整回合事实。

        只在提交点之前的中断使用；precommit 策略拒绝与提交失败保持原语义，
        不绕过它们补写历史。提交失败只记录日志，中止事实仍然发布。
        """
        say = self._text
        if not say or reason in {
            "precommit_rejected",
            "precommit_identity_changed",
            "commit_failed",
        }:
            return
        node = self._node
        role_id = self._turn.role_id
        if not node.roles.has(role_id):
            return
        entry = HistoryEntry(
            "dialogue",
            {"text": say},
            source_id=role_id,
            turn_id=self._turn.token.turn_id,
        )
        try:
            patch = node.roles.apply(role_id, RolePatch.history_append(entry))
        except Exception:
            log.exception("[%s] 中断后的台词提交失败", role_id)
            return
        node.runtime._append_record(
            "turn_partial",
            {
                "role_id": role_id,
                "turn_id": self._turn.token.turn_id,
                "reason": reason,
                "say": say,
                "patch": patch,
            },
        )
        await node.events.emit(
            PartialTurnCommitted(
                role_id=role_id,
                turn_id=self._turn.token.turn_id,
                say=say,
                reason=reason,
                patch=patch,
            )
        )


class Turn:
    """一个已获调度许可的回合，拥有 phase、中止、提交与 settle 状态。

    RoleRuntime 只负责准入；Turn 在叫号后执行 BUILD→生成→READY→COMMIT→DELIVER→
    SETTLE。提交前可取消，提交后只能发补偿事实，settle 完成后才归还角色槽位。
    """

    def __init__(
        self, role_runtime: "RoleRuntime", ticket: "AdmissionTicket"
    ) -> None:
        """绑定准入账本与已批准的取餐票。"""
        self._role_runtime = role_runtime
        self.ticket = ticket
        self.token = ticket.token
        self.state = TurnState(current_token=ticket.token)
        self.knowledge_upto = 0
        self._committed = False
        self._say_stream = _SayStream(self)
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
        return self.state.phase

    @property
    def current_token(self) -> TurnToken | None:
        """当前回合令牌。"""
        return self.state.current_token

    @property
    def can_cancel(self) -> bool:
        """提交点之前可取消。"""
        return self.state.is_precommit()

    @property
    def committed(self) -> bool:
        """历史是否已提交；提交后不可撤回，中断只能发补偿事实。"""
        return self._committed

    def advance_phase(self, phase: TurnPhase) -> None:
        """上报本回合的观测相位（AgentTurnHost）。"""
        self.state.advance_phase(phase)

    def raise_if_aborted(self) -> None:
        """若回合已中止则抛出协作中止异常（AgentTurnHost）。"""
        self.state.raise_if_aborted()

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
        await self._say_stream.say_delta(text)

    async def execute(self) -> TurnResult | None:
        """执行本回合，并在 settle 后返回结果；异常统一落为中止或补偿事实。"""
        self._task = asyncio.create_task(self._run())
        try:
            self.result = await self._task
            return self.result
        except asyncio.CancelledError:
            if self._task.cancelled():
                await self._finish_interrupted("canceled")
                return None
            self._task.cancel()
            if self._committed:
                await self._finish_interrupted("canceled_postcommit")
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
            await self._say_stream.close()
            completed = (
                self.state.phase == TurnPhase.COMPLETED or self._committed
            )
            if not completed and self.state.phase != TurnPhase.ABORTED:
                self.state.advance_phase(TurnPhase.ABORTED)
            if completed:
                self.state.advance_phase(TurnPhase.SETTLING)
            await self._emit_settled(completed)
            if completed:
                self.state.advance_phase(TurnPhase.COMPLETED)
            if not self.settled.done():
                self.settled.set_result(self.result)

    def cancel(self, reason: str = "canceled") -> str:
        """按 phase 取消；返回 canceled / too_late / settled。"""
        if self.state.current_token is None:
            return "settled"
        if not self.state.is_precommit():
            return "too_late"
        self.state.request_abort(reason)
        if self._task is not None and not self._task.done():
            self._task.cancel()
        return "canceled"

    async def _finish_interrupted(
        self, reason: str, phase: TurnPhase | None = None
    ) -> None:
        """回合被打断：提交前发中止事实，提交后只发补偿事实。"""
        if self._committed:
            self.state.advance_phase(TurnPhase.COMPLETED)
            await self._role_runtime.events.emit(
                CompensationNeeded(
                    role_id=self.role_id,
                    turn_id=self.token.turn_id,
                    kind="output_failed",
                    reason=reason,
                )
            )
        else:
            await self._say_stream.commit_partial(reason)
            await self._emit_aborted(reason, phase)

    async def _run(self) -> TurnResult | None:
        """编排一回合：生成 → 提交 → 交付；各相位 helper 可被 extension 覆盖。"""
        node = self._role_runtime
        if not node.roles.has(node.id):
            raise TurnAbortedError("角色不存在", reason="missing_role")
        token = self.token
        self.raise_if_token_invalid(token)
        node.runtime._append_record(
            "turn_started",
            {
                "role_id": self.role_id,
                "turn_id": token.turn_id,
                "turn_seq": token.turn_seq,
                "trigger": self.ticket.trigger,
            },
        )
        turn_start = time.perf_counter()

        prepared = await self._generate(node, token)
        resolved = await self._commit(node, prepared)
        return await self._deliver(node, prepared, resolved, turn_start)

    async def _generate(
        self, node: "RoleRuntime", token: TurnToken
    ) -> PreparedTurn:
        """BUILD + 模型生成 + S11 提交前审查；返回待提交回合。"""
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
        prepared = PreparedTurn(
            role_id=node.id,
            token=token,
            ticket=self.ticket,
            product=outcome.product,
            blocks=tuple(outcome.blocks),
            metrics=dict(outcome.metrics),
        )
        prepared = await node._precommit_policy.review(prepared)
        if prepared is None:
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
        node.runtime._append_record(
            "turn_prepared",
            {
                "role_id": self.role_id,
                "turn_id": token.turn_id,
                "product": prepared.product,
                "metrics": copy.deepcopy(prepared.metrics),
            },
        )
        return prepared

    async def _commit(
        self, node: "RoleRuntime", prepared: PreparedTurn
    ) -> RuntimeResolution:
        """提交点：READY 解析并观察，重新校验后才原子应用 RolePatch。

        ResponseParsed 仍可取消；通过 generation/abort 校验后进入 COMMITTING，
        Role.apply 成功才发 HistoryCommitted，再调用 after_commit。任何保存失败
        都不能发布提交事实或进入 effect/输出交付。
        """
        try:
            resolved = node.runtime.resolve_turn_product(prepared.product)
        except Exception as exc:
            raise TurnAbortedError(
                "Runtime 回合命令解析失败",
                reason="runtime_product_invalid",
                phase=TurnPhase.READY,
            ) from exc
        await node.events.emit(
            ResponseParsed(
                role_id=node.id,
                turn_id=self.token.turn_id,
                response=copy.deepcopy(resolved.response),
                effects=copy.deepcopy(resolved.effects),
            )
        )
        self.raise_if_token_invalid(self.token)
        self.state.advance_phase(TurnPhase.COMMITTING)
        try:
            patch = node.roles.apply(node.id, prepared.product.role_patch)
        except Exception as exc:
            raise TurnAbortedError(
                "角色补丁提交失败",
                reason="commit_failed",
                phase=TurnPhase.COMMITTING,
            ) from exc
        self._committed = True
        node.runtime._append_record(
            "role_patch_committed",
            {
                "role_id": self.role_id,
                "turn_id": self.token.turn_id,
                "patch": patch,
            },
        )
        committed = HistoryCommitted(
            role_id=node.id,
            turn_id=self.token.turn_id,
            patch=patch,
            trigger=copy.deepcopy(self.ticket.trigger),
            knowledge_upto=self.knowledge_upto,
        )
        await node.events.emit(committed)
        try:
            await node._after_commit(committed)
        except Exception:
            log.exception("[%s] after_commit 扩展钩子失败（已隔离）", node.id)
        return resolved

    async def _deliver(
        self,
        node: "RoleRuntime",
        prepared: PreparedTurn,
        resolved: RuntimeResolution,
        turn_start: float,
    ) -> TurnResult:
        """交付：发送效果、组装结果、输出网关交付与指标。"""
        token = self.token
        response = resolved.response
        self.state.advance_phase(TurnPhase.DELIVERING)
        delivered = []
        dropped = 0
        for proposed in resolved.effects:
            effect = replace(
                proposed,
                source_id=node.id,
                meta={
                    **proposed.meta,
                    "origin_turn_id": token.turn_id,
                },
            )
            receipt = await node.send_effect(effect)
            if receipt.accepted:
                delivered.append(effect)
            else:
                dropped += 1

        metrics = dict(prepared.metrics)
        metrics["effect_count"] = len(delivered)
        metrics["effect_attempted"] = len(resolved.effects)
        metrics["effect_dropped"] = dropped
        result = TurnResult(
            role_id=node.id,
            response=response,
            executed=[],
            blocks=list(prepared.blocks),
            spoke=False,
            metrics=dict(metrics),
            turn_id=token.turn_id,
            turn_seq=token.turn_seq,
            effects=delivered,
            knowledge_upto=self.knowledge_upto,
        )
        say_already_streamed = self._say_stream.matches(response.say)
        await node.runtime._output_gateway.dispatch(
            TurnOutput(token, result, say_already_streamed=say_already_streamed)
        )
        result.spoke = any(isinstance(action, Say) for action in result.executed)
        metrics["total_ms"] = round(
            (time.perf_counter() - turn_start) * 1000, 2
        )
        result.metrics["total_ms"] = metrics["total_ms"]
        node.runtime._append_record(
            "turn_completed",
            {
                "role_id": node.id,
                "turn_id": token.turn_id,
                "result": result,
            },
        )
        await node.events.emit(
            TurnCompleted(
                role_id=node.id,
                result=copy.deepcopy(result),
                trigger=copy.deepcopy(self.ticket.trigger),
            )
        )
        self.state.advance_phase(TurnPhase.COMPLETED)
        self.state.reset_abort()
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
        """记录并发出回合中止事实。"""
        self._role_runtime.runtime._append_record(
            "turn_aborted",
            {
                "role_id": self.role_id,
                "turn_id": self.token.turn_id,
                "phase": (phase or self.state.phase).value,
                "reason": reason,
            },
        )
        await self._role_runtime.events.emit(
            TurnAborted(
                role_id=self.role_id,
                turn_id=self.token.turn_id,
                phase=phase or self.state.phase,
                reason=reason,
            )
        )

    async def _emit_settled(self, completed: bool) -> None:
        """发出 settle 事实；此后 RoleRuntime 才能放行下一张票。"""
        await self._role_runtime.events.emit(
            TurnSettled(
                self.role_id,
                self.token.turn_id,
                self.state.phase,
                completed=completed,
            )
        )
