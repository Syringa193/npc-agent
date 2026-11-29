"""传播与有序专项场景（新机制，全离线）。

演示三件事：
- 延迟合并：忙节点收到非紧急影响时不打断，当前回合提交后AUTO 激活进入 pending，
  新回合因“观察入历史”自然看到之前的信息（软 steer）；
- 改图对账：传播途中砍边，影响插件返回受影响目标，runtime 取消其提交前回合；
- 深度预算：互等边不死锁，传播插件的 max_depth 收口循环。
"""

import asyncio
import tempfile

from inbound import direct_event
from conversation.types import Activation, Effect
from conversation.role.types import LLMRequest, LLMResponse
from conversation.turn_events import TurnAborted, TurnCompleted

from tests.support.harness import build


class AlwaysSpeak:
    """每次都说话，便于观察传播步数。"""

    def __init__(self) -> None:
        """初始化调用计数。"""
        self.calls = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """返回带序号的一句话。"""
        self.calls += 1
        return LLMResponse(text='{"version": 1, "say": "话%d", "actions": []}' % self.calls)


def _mutual(channels):
    """建立 elder 与 blacksmith 的双向激活通道。"""
    channels.add("elder", "blacksmith", can_activate=True)
    channels.add("blacksmith", "elder", can_activate=True)


async def deferred_merge() -> dict:
    """忙节点收到非紧急影响：不打断，提交后重提交，历史自然合并两条信息。"""

    class BusyProvider:
        """第一轮阻塞，后续返回正常台词，并记录请求。"""

        def __init__(self) -> None:
            """初始化调用、请求记录与两个同步事件。"""
            self.calls = 0
            self.requests: list[LLMRequest] = []
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def complete(self, request: LLMRequest) -> LLMResponse:
            """第一轮等待 release，后续立即返回。"""
            self.calls += 1
            self.requests.append(request)
            if self.calls == 1:
                self.started.set()
                await self.release.wait()
                return LLMResponse(
                    text='{"version": 1, "say": "先占住这一轮", "actions": []}'
                )
            return LLMResponse(text='{"version": 1, "say": "随后回应", "actions": []}')

    with tempfile.TemporaryDirectory() as d:
        provider = BusyProvider()
        h = await build(
            provider,
            save_dir=d,
            graph_edit=lambda c: c.add(
                "elder", "blacksmith", can_activate=True
            ),
        )
        seed = asyncio.create_task(
            h.pipeline.submit(direct_event("blacksmith", {"text": "占住这一轮"}))
        )
        await provider.started.wait()
        # 非紧急影响在忙时被缓冲（不打断），settle 后出票，观察自然合并。
        speech = asyncio.create_task(
            h.pipeline.deliver_effect(
                Effect(
                    source_id="elder",
                    target_id="blacksmith",
                    kind="speech",
                    data={"text": "村北有光"},
                    activation=Activation.AUTO,
                )
            )
        )
        await asyncio.sleep(0.05)
        assert provider.calls == 1, provider.calls
        provider.release.set()
        await seed
        await speech
        await h.pipeline.wait_idle()

        assert provider.calls == 2, provider.calls
        merged = "\n".join(m.content for m in provider.requests[1].messages)
        assert "村北有光" in merged, merged
        return {
            "requests": provider.calls,
            "merged_contains_info": True,
            "note": "忙时不打断；提交后重提交，观察在历史中自然合并",
        }


async def edge_cut_reconcile() -> dict:
    """传播途中砍边：受影响目标提交前的回合被取消。"""

    class BlockSecond:
        """第一句立即返回，第二轮阻塞以等待改图对账。"""

        def __init__(self) -> None:
            """初始化调用计数与同步事件。"""
            self.calls = 0
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def complete(self, request: LLMRequest) -> LLMResponse:
            """第一轮返回话头，第二轮等待 release。"""
            self.calls += 1
            if self.calls == 1:
                return LLMResponse(text='{"version": 1, "say": "话头", "actions": []}')
            self.started.set()
            await self.release.wait()
            return LLMResponse(
                text='{"version": 1, "say": "本该被取消", "actions": []}'
            )

    with tempfile.TemporaryDirectory() as d:
        provider = BlockSecond()
        h = await build(
            provider,
            save_dir=d,
            graph_edit=lambda c: c.add(
                "elder", "blacksmith", can_activate=True
            ),
        )
        aborted: list[str] = []
        spoke: list[str] = []
        h.events.on_event(TurnAborted, lambda e: aborted.append(e.role_id))
        h.events.on_event(
            TurnCompleted,
            lambda e: spoke.append(e.role_id) if e.result.spoke else None,
        )
        seed = asyncio.create_task(
            h.pipeline.submit(direct_event("elder", {"text": "起个话头"}))
        )
        await provider.started.wait()
        await h.pipeline.update_edge("elder", "blacksmith")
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


async def depth_budget() -> dict:
    """互等边不死锁：传播深度预算收口循环。"""
    with tempfile.TemporaryDirectory() as d:
        provider = AlwaysSpeak()
        h = await build(provider, save_dir=d, graph_edit=_mutual)
        h.routing.set_permission(
            "elder", "blacksmith", {"can_activate": True}
        )
        h.routing.set_permission(
            "blacksmith", "elder", {"can_activate": True}
        )
        await asyncio.wait_for(
            h.pipeline.submit_batch([direct_event("elder", {"text": "甲"})]),
            timeout=10,
        )
        await asyncio.wait_for(h.pipeline.wait_idle(), timeout=10)
        assert 2 <= provider.calls <= 10, provider.calls
        return {
            "turns": provider.calls,
            "note": "互等边不死锁；传播插件 max_depth 收口",
        }


async def run() -> dict:
    """运行传播与有序三个专项场景。"""
    return {
        "deferred_merge": await deferred_merge(),
        "edge_cut_reconcile": await edge_cut_reconcile(),
        "depth_budget": await depth_budget(),
    }
