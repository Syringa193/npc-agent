"""runtime 数据完整性与单槽位语义（核心验收）。"""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from tests.support.harness import build as build_scenario
from conversation.plugins.defaults.edge_permissions import parse_permission
from conversation.role import RoleProfile
from conversation.role.context.builder import ContextBuilder
from conversation.role.context.contributors import (
    default_contributors,
)
from conversation.role.store import JsonRoleStore
from pipeline import Pipeline
from conversation.types import Effect
from conversation.types import LLMRequest, LLMResponse
from conversation.turn_events import (
    CompensationNeeded,
    EffectDropped,
    RoleClosed,
)
from tests.support.roles import make_card


class AlwaysSpeak:
    """每次返回递增台词。"""

    def __init__(self) -> None:
        """初始化调用计数。"""
        self.calls = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """返回一句话。"""
        self.calls += 1
        return LLMResponse(
            text=json.dumps(
                {"say": f"say{self.calls}", "actions": []}, ensure_ascii=False
            )
        )


class GatedSpeak:
    """在闸门处阻塞的 provider。"""

    def __init__(self) -> None:
        """创建闸门与调用计数。"""
        self.gate = asyncio.Event()
        self.calls = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """计数后等待放行。"""
        self.calls += 1
        number = self.calls
        await self.gate.wait()
        return LLMResponse(
            text=json.dumps(
                {"say": f"say{number}", "actions": []}, ensure_ascii=False
            )
        )


class RuntimeIntegrityTest(unittest.IsolatedAsyncioTestCase):
    """单槽位、记录与顶替语义。"""

    async def test_direct_reply_records_observation_then_commits(self):
        """直接对话：观察先入历史，提交后追加台词，回执有结果。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(AlwaysSpeak(), save_dir=directory)
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "你好"},
                source_id="player",
                intent="reply",
            )
            self.assertIsNotNone(result)
            self.assertEqual(result.response.say, "say1")
            history = h.pipeline.get_role_history("blacksmith")
            self.assertEqual(
                [
                    (
                        entry.kind,
                        entry.payload.get("text") or entry.payload.get("say"),
                    )
                    for entry in history
                ],
                [("observation", "你好"), ("dialogue", "say1")],
            )
            view = h.pipeline.get_role_view("blacksmith")
            self.assertEqual(view.turn_count, 1)

    async def test_running_replacement_discards_old_result(self):
        """运行中顶替：旧回执为 None，旧结果不提交，两条观察都保留。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = GatedSpeak()
            h = await build_scenario(provider, save_dir=directory)
            first = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "first"},
                    source_id="player",
                    intent="reply",
                )
            )
            await asyncio.sleep(0.05)
            second = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "second"},
                    source_id="player",
                    intent="reply",
                )
            )
            await asyncio.sleep(0.1)
            provider.gate.set()
            self.assertIsNone(await first)
            result = await second
            self.assertEqual(result.response.say, "say2")
            history = h.pipeline.get_role_history("blacksmith")
            self.assertEqual(
                [
                    (
                        entry.kind,
                        entry.payload.get("text") or entry.payload.get("say"),
                    )
                    for entry in history
                ],
                [
                    ("observation", "first"),
                    ("observation", "second"),
                    ("dialogue", "say2"),
                ],
            )
            await h.pipeline.wait_idle()

    async def test_non_activatable_observation_does_not_interrupt(self):
        """can_activate=False：只记录观察，不打断在途回合。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = GatedSpeak()
            h = await build_scenario(provider, save_dir=directory)
            running = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "first"},
                    source_id="player",
                    intent="reply",
                )
            )
            await asyncio.sleep(0.05)
            note = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "note"},
                source_id="world",
                can_activate=False,
            )
            self.assertIsNone(note)
            self.assertEqual(provider.calls, 1)
            provider.gate.set()
            result = await running
            self.assertEqual(result.response.say, "say1")
            history = h.pipeline.get_role_history("blacksmith")
            contents = [
                entry.payload.get("text") or entry.payload.get("say")
                for entry in history
            ]
            self.assertIn("note", contents)
            await h.pipeline.wait_idle()

    async def test_deferred_speech_does_not_interrupt_and_merges(self):
        """非紧急节点影响：忙时缓冲，提交后重提交，新回合看到此前信息。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = GatedSpeak()
            h = await build_scenario(provider, save_dir=directory)
            h.edge_permissions._permissions[("elder", "blacksmith")] = parse_permission(
                {"can_activate": True}
            )
            running = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "first"},
                    source_id="player",
                    intent="reply",
                )
            )
            await asyncio.sleep(0.05)
            deferred = await h.pipeline.deliver_effect(
                Effect(
                    source_id="elder",
                    target_id="blacksmith",
                    kind="speech",
                    data={"text": "ambient"},
                    activate=True,
                )
            )
            self.assertTrue(deferred.accepted)
            self.assertEqual(deferred.reason, "deferred")
            self.assertIsNone(deferred.turn_result)
            self.assertEqual(provider.calls, 1)
            provider.gate.set()
            await running
            await asyncio.sleep(0.1)
            await h.pipeline.wait_idle()
            self.assertEqual(provider.calls, 2)
            history = h.pipeline.get_role_history("blacksmith")
            self.assertIn(
                "elder对你说：ambient",
                [entry.payload.get("text") for entry in history],
            )

    async def test_close_role_cancels_and_archives(self):
        """close_role：取消在途回合并归档角色。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = GatedSpeak()
            h = await build_scenario(provider, save_dir=directory)
            closed = []
            h.events.on_event(RoleClosed, closed.append)
            running = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "first"},
                    source_id="player",
                    intent="reply",
                )
            )
            await asyncio.sleep(0.05)
            await h.pipeline.close_role("blacksmith", "test")
            self.assertIsNone(await running)
            self.assertIsNone(h.pipeline.get_role_view("blacksmith"))
            self.assertEqual([e.role_id for e in closed], ["blacksmith"])
            await h.pipeline.wait_idle()

    async def test_open_role_is_idempotent(self):
        """重复打开同一角色不替换节点运行时，避免旧工作被遗弃。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(AlwaysSpeak(), save_dir=directory)
            runtime = h.pipeline.runtime.get_role_runtime("blacksmith")
            self.assertIsNotNone(runtime)
            await h.pipeline.open_role(
                RoleProfile.from_card(h.cards[0])
            )
            self.assertIs(
                h.pipeline.runtime.get_role_runtime("blacksmith"),
                runtime,
            )

    async def test_wait_idle_ignores_held_requests(self):
        """被插件持留的排队请求不算忙，wait_idle 不应被它卡住。"""

        class HoldRule:
            """所有请求都持留，直到显式释放。"""

            def __init__(self) -> None:
                """初始化释放标记。"""
                self.release = False

            def order(self, requests):
                """保持到达顺序。"""
                return list(requests)

            def is_ready(self, request) -> bool:
                """释放前一律不可派发。"""
                return self.release

        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(AlwaysSpeak(), save_dir=directory)
            api = h.pipeline.make_api()
            rule = HoldRule()
            api.register_scheduler_readiness(rule.is_ready)
            task = asyncio.create_task(
                h.pipeline.perceive_role(
                    "blacksmith",
                    {"text": "hold"},
                    source_id="player",
                    intent="reply",
                )
            )
            await asyncio.sleep(0.05)
            await asyncio.wait_for(h.pipeline.wait_idle(), timeout=0.5)
            self.assertFalse(task.done())
            rule.release = True
            api.views.scheduler.wake()
            await task
            await h.pipeline.wait_idle()
            api.close()

    async def test_unknown_target_effect_is_dropped(self):
        """投递到不存在的节点：返回 None 并发 EffectDropped。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(AlwaysSpeak(), save_dir=directory)
            dropped = []
            h.events.on_event(EffectDropped, dropped.append)
            result = await h.pipeline.deliver_effect(
                Effect("game", "ghost", "activate")
            )
            self.assertFalse(result.accepted)
            self.assertEqual(result.reason, "unknown_target")
            self.assertEqual([e.reason for e in dropped], ["unknown_target"])

    async def test_output_failure_emits_compensation(self):
        """输出交付失败：发 output_failed 补偿事实，回合仍以空执行结果结束。"""

        class FailingSink:
            """总是抛异常的输出汇点替身。"""

            async def execute(self, role_id, action):
                """模拟交付失败。"""
                raise RuntimeError("boom")

        class DummyGame:
            """最小游戏端口替身。"""

            def get_world_state(self):
                """返回空世界状态。"""
                return {}

            def get_role_view(self, role_id):
                """返回空角色视图。"""
                return {}

            def apply_state_update(self, updates):
                """忽略廉价状态更新。"""
                return None

        with tempfile.TemporaryDirectory() as directory:
            builder = ContextBuilder()
            for contributor in default_contributors("世界"):
                builder.register(contributor)
            pipeline = Pipeline(
                llm_provider=AlwaysSpeak(),
                context_builder=builder,
                role_store=JsonRoleStore(Path(directory)),
                game_input=DummyGame(),
                game_output=FailingSink(),
            )
            await pipeline.open_role(RoleProfile.from_card(make_card("x")))
            compensations = []
            pipeline.events.on_event(CompensationNeeded, compensations.append)
            result = await pipeline.perceive_role(
                "x",
                {"text": "hello"},
                source_id="player",
                intent="reply",
            )
            self.assertIsNotNone(result)
            self.assertEqual(result.executed, [])
            self.assertEqual(
                [c.kind for c in compensations], ["output_failed"]
            )
            await pipeline.wait_idle()
