"""波前图专项场景：G 覆盖合并 / H 剧本时间轴 / I 互等不死锁 / J 配额 / K 改图对账。

运行：python -m scenarios.run_all。全离线。激活权威在节点，调度器只发许可；
步数预算按级联（cascade）计，scheduler.steps 观测。
"""

import asyncio
import tempfile

from npc_agent.inbound import direct_event
from npc_agent.shared.inputs import UpdateEdge
from npc_agent.shared.llm_messages import LLMRequest, LLMResponse
from npc_agent.shared.turn import TurnAborted, TurnCompleted, TurnToken

from .harness import build


class AlwaysSpeak:
    def __init__(self) -> None:
        self.calls = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.calls += 1
        return LLMResponse(text='{"say": "话%d", "actions": []}' % self.calls)


def _mutual(channels):
    channels.add("elder", "blacksmith", can_activate=True)
    channels.add("blacksmith", "elder", can_activate=True)


async def override_merge() -> dict:
    """G：说话途中两条激活消息覆盖当前回合，信箱合并成一次新请求。"""

    class BusyProvider:
        def __init__(self) -> None:
            self.calls = 0
            self.requests: list[LLMRequest] = []
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def complete(self, request: LLMRequest) -> LLMResponse:
            self.calls += 1
            self.requests.append(request)
            if self.calls == 1:
                self.started.set()
                await self.release.wait()
                return LLMResponse(text='{"say": "先占住这一轮", "actions": []}')
            return LLMResponse(text='{"say": "合并回应", "actions": []}')

    with tempfile.TemporaryDirectory() as d:
        provider = BusyProvider()
        h = await build(
            provider,
            save_dir=d,
            graph_edit=lambda c: c.add("elder", "blacksmith", can_activate=True),
        )
        seed = asyncio.create_task(
            h.pipeline.submit(direct_event("blacksmith", "占住这一轮"))
        )
        await provider.started.wait()
        # blacksmith 正说话：两条激活消息沿边到达，覆盖当前回合并堆积信箱
        token = TurnToken("seed:1", "elder", 1, 0)
        await h.pipeline.runtime.propagate_speech("elder", "村北有光", token)
        await h.pipeline.runtime.propagate_speech("elder", "汤姆往北走了", token)
        provider.release.set()
        await seed
        await h.pipeline.wait_idle()

        assert provider.calls == 2, provider.calls
        merged = "\n".join(m.content for m in provider.requests[1].messages)
        assert "村北有光" in merged and "汤姆往北走了" in merged
        return {
            "requests": provider.calls,
            "merged_contains_both": True,
            "note": "激活消息覆盖提交前回合，信箱两条信息合并成一次新请求",
        }


async def scripted_timeline() -> dict:
    """H：游戏按时间轴改图——收权前后，同一句输入驱动的轮数不同。"""
    with tempfile.TemporaryDirectory() as d:
        provider = AlwaysSpeak()
        h = await build(provider, save_dir=d, graph_edit=_mutual, max_wavefront_steps=4)
        await h.pipeline.submit(direct_event("elder", "起个话头"))
        rounds_full = h.pipeline.runtime.scheduler.steps
        assert rounds_full == 4, rounds_full

        await h.pipeline.submit(UpdateEdge("blacksmith", "elder"))
        assert h.edges.edge("blacksmith", "elder") is None
        await h.pipeline.submit(direct_event("elder", "再说一句"))
        rounds_cut = h.pipeline.runtime.scheduler.steps
        assert rounds_cut == 2, rounds_cut

        return {
            "rounds_before_cut": rounds_full,
            "rounds_after_cut": rounds_cut,
            "note": "导演即数据：改图就改变了传播能走多远",
        }


async def mutual_no_deadlock() -> dict:
    """I：a↔b 互相有边且同时可启动——信箱模型不死锁，步数预算收口。"""
    with tempfile.TemporaryDirectory() as d:
        provider = AlwaysSpeak()
        h = await build(provider, save_dir=d, graph_edit=_mutual, max_wavefront_steps=6)
        await h.pipeline.submit_batch(
            [direct_event("elder", "甲"), direct_event("blacksmith", "乙")]
        )
        assert h.pipeline.runtime.scheduler.steps == 6, h.pipeline.runtime.scheduler.steps
        assert provider.calls == 6, provider.calls
        return {
            "steps": h.pipeline.runtime.scheduler.steps,
            "note": "互等边不死锁；步数预算收口",
        }


async def speaker_quota() -> dict:
    """J：说话人配额——互聊再热烈，每角色每级联也最多说 N 次。"""
    with tempfile.TemporaryDirectory() as d:
        provider = AlwaysSpeak()
        h = await build(
            provider, save_dir=d, graph_edit=_mutual,
            max_wavefront_steps=24, max_turns_per_role=2,
        )
        await h.pipeline.submit(direct_event("elder", "起个话头"))
        budget = h.pipeline.runtime.scheduler.snapshot()["budget"]
        assert budget["steps"] == 4, budget
        assert all(n <= 2 for n in budget["role_steps"].values()), budget
        return {
            "steps": budget["steps"],
            "role_steps": budget["role_steps"],
            "note": "每角色每级联最多 2 次发言，配额收口",
        }


async def graph_reconcile() -> dict:
    """K：改图对账——传播途中砍边，目标提交前的回合被取消，不浪费 token。"""

    class BlockSecond:
        def __init__(self) -> None:
            self.calls = 0
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def complete(self, request: LLMRequest) -> LLMResponse:
            self.calls += 1
            if self.calls == 1:
                return LLMResponse(text='{"say": "话头", "actions": []}')
            self.started.set()
            await self.release.wait()
            return LLMResponse(text='{"say": "本该被取消", "actions": []}')

    with tempfile.TemporaryDirectory() as d:
        provider = BlockSecond()
        h = await build(
            provider,
            save_dir=d,
            graph_edit=lambda c: c.add("elder", "blacksmith", can_activate=True),
        )
        aborted: list[str] = []
        spoke: list[str] = []
        h.events.on_event(TurnAborted, lambda e: aborted.append(e.role_id))
        h.events.on_event(
            TurnCompleted,
            lambda e: spoke.append(e.role_id) if e.result.spoke else None,
        )
        seed = asyncio.create_task(h.pipeline.submit(direct_event("elder", "起个话头")))
        await provider.started.wait()
        # 砍掉 elder->blacksmith：influence 对账取消 blacksmith 提交前回合
        await h.pipeline.submit(UpdateEdge("elder", "blacksmith"))
        provider.release.set()
        await seed
        await h.pipeline.wait_idle()

        assert "blacksmith" in aborted, aborted
        assert "blacksmith" not in spoke, spoke
        assert "elder" in spoke, spoke
        return {
            "aborted": aborted,
            "spoke": spoke,
            "note": "改图即对账：提交前受影响回合被取消，已说话的 elder 不回滚",
        }


async def run() -> dict:
    return {
        "G_override_merge": await override_merge(),
        "H_scripted_timeline": await scripted_timeline(),
        "I_mutual_no_deadlock": await mutual_no_deadlock(),
        "J_speaker_quota": await speaker_quota(),
        "K_graph_reconcile": await graph_reconcile(),
    }