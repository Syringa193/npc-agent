"""子进程崩溃夹具：在模型请求、效果发送或恢复事件处阻塞，等待父进程 kill。

只用于真实进程崩溃测试；运行时会先把对应阶段的事实写进 JSONL 再写 marker。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from conversation.role.context.builder import ContextBuilder
from conversation.role.store.record_store import JsonRecordStore
from conversation.role.types import LLMResponse
from conversation.extension.meeting import MeetingRequest, MeetingRuntime
from conversation.runtime import SingleRuntime
from conversation.runtime.role_runtime import RoleRuntime
from conversation.turn_events import TurnRecovered
from conversation.types import Activation, EffectResult, GameView
from outbound.output_port import ActionResult
from pipeline import Pipeline
from tests.support.roles import make_card


class _CrashGame:
    """最小游戏端口；postcommit 模式下在动作执行处阻塞。"""

    def __init__(self, marker: Path, block_dispatch: bool) -> None:
        """绑定 marker 与阻塞模式。"""
        self._marker = marker
        self._block_dispatch = block_dispatch

    def get_role_view(self, role_id: str) -> GameView:
        """返回一个稳定的游戏视图。"""
        return GameView(role_id, {"time_of_day": "day"}, revision=0)

    async def execute(self, role_id: str, action):
        """执行动作；postcommit 模式下写 marker 后永久阻塞。"""
        if self._block_dispatch:
            self._marker.write_text("dispatch", encoding="utf-8")
            await asyncio.Event().wait()
        return ActionResult(True)


class _CrashProvider:
    """最小 provider；precommit 模式下在模型请求处写 marker 后阻塞。"""

    def __init__(
        self, marker: Path, block_request: bool, with_effect: bool = False
    ) -> None:
        """绑定 marker、请求阻塞与效果声明模式。"""
        self._marker = marker
        self._block_request = block_request
        self._with_effect = with_effect

    async def complete(self, request):
        """返回固定 JSON；precommit 模式下永久阻塞。"""
        if self._block_request:
            self._marker.write_text("request", encoding="utf-8")
            await asyncio.Event().wait()
        payload = {"say": "recovered", "actions": []}
        if self._with_effect:
            payload["effects"] = [{"kind": "block", "target": "other"}]
        return LLMResponse(text=json.dumps(payload))


async def _run(mode: str, directory: str, marker: Path) -> None:
    """装配最小管线并启动一个回合，随后阻塞到父进程 kill。"""
    game = _CrashGame(marker, block_dispatch=mode == "postcommit")
    provider = _CrashProvider(
        marker,
        block_request=mode in {"precommit", "meeting"},
        with_effect=mode == "effect",
    )
    runtime_cls = MeetingRuntime if mode == "meeting" else SingleRuntime

    if mode == "commit":
        class _CommitRoleRuntime(RoleRuntime):
            """在提交后、effect 发送前阻塞的节点账本。"""

            async def _after_commit(self, event) -> None:
                """写 marker 后永久阻塞。"""
                marker.write_text("commit", encoding="utf-8")
                await asyncio.Event().wait()

        class _CommitRuntime(SingleRuntime):
            """使用提交后阻塞节点的 runtime。"""

            _role_runtime_class = _CommitRoleRuntime

        runtime_cls = _CommitRuntime

    pipeline = Pipeline(
        llm_provider=provider,
        context_builder=ContextBuilder(),
        record_store=JsonRecordStore(Path(directory) / "records.jsonl"),
        game_input=game,
        game_output=game,
        runtime_cls=runtime_cls,
        recovery_cache_path=Path(directory) / "recovery-cache.json",
    )
    if mode == "effect":
        async def block_effect(node, effect):
            """写 marker 后永久阻塞在效果处理器内。"""
            marker.write_text("effect", encoding="utf-8")
            await asyncio.Event().wait()
            return EffectResult(True, "blocked")

        pipeline.runtime.effects.register(
            "block", block_effect, "阻塞效果", declarable=True
        )
    if mode == "recover":
        async def hold_recovered(event):
            """恢复事实落地后写 marker 并永久阻塞。"""
            marker.write_text("recovered", encoding="utf-8")
            await asyncio.Event().wait()

        pipeline.events.on_event(TurnRecovered, hold_recovered)
    await pipeline.open_role(make_card("npc"))
    if mode in {"effect", "meeting"}:
        await pipeline.open_role(make_card("other"))
    if mode == "meeting":
        asyncio.create_task(
            pipeline.submit(
                MeetingRequest(("npc", "other"), "crash", "meeting:crash")
            )
        )
    elif mode != "recover":
        asyncio.create_task(
            pipeline.perceive_role(
                "npc",
                {"text": "crash"},
                source_id="game",
                activation=Activation.FORCE,
            )
        )
    await asyncio.Event().wait()


def main() -> None:
    """入口：mode / 目录 / marker 路径。"""
    mode, directory, marker = sys.argv[1:4]
    asyncio.run(_run(mode, directory, Path(marker)))


if __name__ == "__main__":
    main()
