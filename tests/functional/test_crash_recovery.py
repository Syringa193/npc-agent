"""真实进程崩溃后的启动对账：kill 子进程后重建并在同一记录流上恢复。"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from conversation.role.context.builder import ContextBuilder
from conversation.role.store.record_store import JsonRecordStore
from conversation.role.types import LLMResponse
from conversation.turn_events import CompensationNeeded, TurnRecovered
from conversation.types import GameView
from outbound.output_port import ActionResult
from pipeline import Pipeline
from tests.support.roles import make_card

ROOT = Path(__file__).resolve().parents[2]


class _Provider:
    """恢复用最小 provider。"""

    def __init__(self) -> None:
        """初始化调用计数。"""
        self.calls = 0

    async def complete(self, request):
        """返回固定 JSON 台词。"""
        self.calls += 1
        return LLMResponse(
            text=json.dumps({"say": "recovered", "actions": []})
        )


class _Game:
    """恢复用最小游戏端口。"""

    def get_role_view(self, role_id: str) -> GameView:
        """返回稳定视图。"""
        return GameView(role_id, {}, revision=0)

    async def execute(self, role_id: str, action):
        """接受所有动作。"""
        return ActionResult(True)


class CrashRecoveryTest(unittest.IsolatedAsyncioTestCase):
    """在提交前与提交后 kill 子进程，验证修复与重开边界。"""

    def _kill_child(self, mode: str, directory: str) -> None:
        """启动崩溃子进程，等到 marker 后 kill。"""
        marker = Path(directory) / f"marker-{mode}.txt"
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "tests.support.crash_runner",
                mode,
                directory,
                str(marker),
            ],
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        deadline = time.time() + 15
        while time.time() < deadline and not marker.exists():
            if process.poll() is not None:
                break
            time.sleep(0.05)
        if not marker.exists():
            process.kill()
            _, stderr = process.communicate(timeout=5)
            self.fail(
                "崩溃子进程未到达阻塞点: "
                + stderr.decode("utf-8", errors="replace")
            )
        process.kill()
        process.wait(timeout=10)
        if process.stdout is not None:
            process.stdout.close()
        if process.stderr is not None:
            process.stderr.close()

    async def _recover(self, directory: str):
        """在同一记录流上重建会话并触发启动对账。"""
        provider = _Provider()
        game = _Game()
        pipeline = Pipeline(
            llm_provider=provider,
            context_builder=ContextBuilder(),
            record_store=JsonRecordStore(Path(directory) / "records.jsonl"),
            game_input=game,
            game_output=game,
        )
        recovered = []
        compensations = []
        pipeline.events.on_event(TurnRecovered, recovered.append)
        pipeline.events.on_event(CompensationNeeded, compensations.append)
        await pipeline.open_role(make_card("npc"))
        await asyncio.wait_for(pipeline.wait_idle(), timeout=5.0)
        return pipeline, provider, recovered, compensations

    async def test_precommit_kill_repairs_and_restarts(self):
        """模型请求中 kill：修复为 aborted 并重开新 Turn。"""
        with tempfile.TemporaryDirectory() as directory:
            self._kill_child("precommit", directory)
            pipeline, provider, recovered, compensations = await self._recover(
                directory
            )
            self.assertEqual(
                [turn.status for turn in pipeline.recovery_report.turns],
                ["started_precommit"],
            )
            self.assertEqual(provider.calls, 1)
            self.assertEqual(len(recovered), 1)
            self.assertEqual(compensations, [])
            self.assertTrue(
                any(
                    record.kind == "turn_recovered"
                    for record in pipeline.records.read()
                )
            )

    async def test_postcommit_kill_repairs_without_restart(self):
        """动作分发中 kill：只补偿，不重放模型或动作。"""
        with tempfile.TemporaryDirectory() as directory:
            self._kill_child("postcommit", directory)
            pipeline, provider, recovered, compensations = await self._recover(
                directory
            )
            self.assertEqual(
                [turn.status for turn in pipeline.recovery_report.turns],
                ["started_postcommit"],
            )
            self.assertEqual(provider.calls, 0)
            self.assertEqual(len(recovered), 1)
            self.assertEqual(len(compensations), 1)
            self.assertEqual(
                compensations[0].kind, "recovered_postcommit"
            )
            self.assertTrue(
                any(
                    record.kind == "action_intent"
                    for record in pipeline.records.read()
                )
            )


    async def test_commit_kill_repairs_without_restart(self):
        """提交后、effect 发送前 kill：只补偿，不重放模型或动作。"""
        with tempfile.TemporaryDirectory() as directory:
            self._kill_child("commit", directory)
            pipeline, provider, recovered, compensations = await self._recover(
                directory
            )
            self.assertEqual(
                [turn.status for turn in pipeline.recovery_report.turns],
                ["started_postcommit"],
            )
            self.assertEqual(provider.calls, 0)
            self.assertEqual(len(recovered), 1)
            self.assertEqual(
                [item.kind for item in compensations],
                ["recovered_postcommit"],
            )
            kinds = [record.kind for record in pipeline.records.read()]
            self.assertIn("role_patch_committed", kinds)
            self.assertNotIn("action_intent", kinds)

    async def test_effect_send_kill_leaves_sent_without_result(self):
        """效果发送中 kill：保留发送事实，恢复只补偿且不重发。"""
        with tempfile.TemporaryDirectory() as directory:
            self._kill_child("effect", directory)
            pipeline, provider, recovered, compensations = await self._recover(
                directory
            )
            self.assertEqual(
                [turn.status for turn in pipeline.recovery_report.turns],
                ["started_postcommit"],
            )
            self.assertEqual(provider.calls, 0)
            self.assertEqual(
                [item.kind for item in compensations],
                ["recovered_postcommit"],
            )
            kinds = [record.kind for record in pipeline.records.read()]
            self.assertIn("effect_sent", kinds)
            self.assertNotIn("effect_result", kinds)

    async def test_recovery_kill_resumes_persisted_restart(self):
        """恢复中再崩：事实不重复上报，已记录的重开意图继续执行。"""
        with tempfile.TemporaryDirectory() as directory:
            self._kill_child("precommit", directory)
            self._kill_child("recover", directory)
            pipeline, provider, recovered, compensations = await self._recover(
                directory
            )
            self.assertEqual(pipeline.recovery_report.turns, ())
            self.assertEqual(recovered, [])
            self.assertEqual(compensations, [])
            self.assertEqual(provider.calls, 1)
            self.assertTrue(
                any(
                    record.kind == "turn_started"
                    and record.data.get("origin_turn_id")
                    for record in pipeline.records.read()
                )
            )

    async def test_phantom_commit_detected_without_restart(self):
        """历史已落盘但缺提交标记：识别为已提交，只补偿不重放。"""
        from conversation.role.types import HistoryEntry, RolePatch, TurnToken
        from conversation.types import Activation, Effect

        with tempfile.TemporaryDirectory() as directory:
            store = JsonRecordStore(Path(directory) / "records.jsonl")
            first = Pipeline(
                llm_provider=_Provider(),
                context_builder=ContextBuilder(),
                record_store=store,
                game_input=_Game(),
                game_output=_Game(),
            )
            await first.open_role(make_card("npc"))
            runtime = first.runtime
            token = runtime.new_turn_token("npc", 1, "")
            trigger = Effect(
                source_id="game",
                target_id="npc",
                kind="perceive",
                data={"text": "crash"},
                activation=Activation.FORCE,
            )
            runtime._append_record(
                "turn_started",
                {
                    "role_id": "npc",
                    "turn_id": token.turn_id,
                    "turn_seq": token.turn_seq,
                    "generation": token.generation,
                    "trigger": trigger,
                    "observation_seq": 0,
                    "strength": "queued",
                    "meta": {},
                },
            )
            # 角色历史已 fsync，但 role_patch_committed 标记尚未写入（掉电窗口）。
            first.roles.apply(
                "npc",
                RolePatch.history_append(
                    HistoryEntry(
                        "speech",
                        {"text": "phantom"},
                        source_id="npc",
                        turn_id=token.turn_id,
                        lane="assistant",
                        source_kind="role",
                        relation="self",
                        step=0,
                        renderer="self_speech",
                        render_version=1,
                    )
                ),
            )
            await first.close()

            pipeline, provider, recovered, compensations = await self._recover(
                directory
            )
            self.assertEqual(
                [turn.status for turn in pipeline.recovery_report.turns],
                ["started_postcommit"],
            )
            self.assertEqual(provider.calls, 0)
            self.assertEqual(
                [item.kind for item in compensations],
                ["recovered_postcommit"],
            )
            kinds = [record.kind for record in pipeline.records.read()]
            self.assertNotIn("role_patch_committed", kinds)
