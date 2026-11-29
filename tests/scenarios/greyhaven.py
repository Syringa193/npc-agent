"""灰港五幕信息行为演示：记忆 / 秘密 / 关系 / 摘要 / 衰减 / 存档。

覆盖：
- 第 1 幕：秘密按信任门控；离屏事件只到达该知道的角色。
- 第 2 幕：承诺生效时秘密可揭示，承诺破裂后不再揭示。
- 第 3–5 幕：摘要跨越时间保留，谣言按游戏时间衰减。
- 第 4 幕：角色退场后，关于她的记忆仍留在活人/存档里。
- 第 5 幕：记忆存档往返后仍能召回。

全离线，不调用真实模型。
"""

import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

from conversation.role.store.memory import (
    MemoryStore,
    summarize_records,
)
from inbound import direct_event
from conversation.role.types import LLMRequest, LLMResponse

from tests.support.harness import build

STORY = Path(__file__).resolve().parent.parent / "content" / "greyhaven"
SECRET = "我看见镇长把塔钥匙交给了塞拉斯。"
PUBLIC_VERSION = "我什么都没看见。"


class ScriptedProvider:
    """按顺序返回预设台词，并保留每次请求供断言。"""

    def __init__(self, lines: list[str]) -> None:
        """复制台词序列并初始化请求记录。"""
        self._lines = list(lines)
        self.requests: list[LLMRequest] = []

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """返回下一句台词；用尽后返回省略号。"""
        self.requests.append(request)
        line = self._lines.pop(0) if self._lines else "……"
        return LLMResponse(text='{"version": 1, "say": "%s", "actions": []}' % line)

    def prompt(self) -> str:
        """把最近一次请求的消息拼成可断言文本。"""
        request = self.requests[-1]
        return "\n".join(message.content for message in request.messages)


@asynccontextmanager
async def _scenario(provider, store: MemoryStore | None = None):
    """用临时存档目录装配灰港故事，并产出 harness 与记忆库。"""
    with tempfile.TemporaryDirectory() as save_dir:
        h = await build(
            provider,
            save_dir=save_dir,
            content_dir=STORY,
            memory_store=store,
        )
        yield h, h.stack.memory


def _view(
    *,
    time: str,
    location: str,
    present: list[str],
    trust: float = 0.5,
    time_index: float = 0.0,
    events: list[dict] | None = None,
    secret: bool = False,
    secret_requires_promise: str = "",
    promises: list[dict] | None = None,
    summaries: list[dict] | None = None,
    goals: list[str] | None = None,
) -> dict:
    """构造一份游戏侧提供的角色可见记忆视图。"""
    memory = {
        "time": time,
        "time_index": time_index,
        "location": location,
        "present_roles": present,
        "relationships": {"player": {"trust": trust, "warmth": 0.3}},
        "mood": {"emotion": "恐惧", "intensity": 0.8, "cause": "塔里的尸体"},
        "goals": goals or ["重燃守夜灯", "保护镇长"],
        "promises": promises or [],
        "evidence": ["钥匙碎片"],
        "events": events or [],
    }
    if secret:
        memory["secrets"] = [
            {
                "id": "eileen_saw_aldric",
                "text": SECRET,
                "public_version": PUBLIC_VERSION,
                "min_trust": 0.7,
                "requires_promise": secret_requires_promise,
            }
        ]
    if summaries:
        memory["summaries"] = summaries
    return {"_memory": memory}


async def act1_secret_and_offscreen() -> dict:
    """第 1 幕：秘密按信任门控，离屏事件只到达该知道的角色。"""
    provider = ScriptedProvider(
        [
            "我什么都没看见。",
            "……你保证不告诉别人。",
            "我得去磨坊。",
            "我一直在礼拜堂。",
        ]
    )
    async with _scenario(provider) as (h, store):
        h.game.set_role_view(
            "eileen",
            _view(
                time="长夜祭深夜",
                location="礼拜堂",
                present=["玩家", "艾琳"],
                trust=0.4,
                secret=True,
            ),
        )
        await h.pipeline.submit(direct_event("eileen", {"text": "你看见谁上塔了吗？"}))
        low_trust = provider.prompt()

        h.game.set_role_view(
            "eileen",
            _view(
                time="长夜祭深夜",
                location="礼拜堂",
                present=["玩家", "艾琳"],
                trust=0.8,
                secret=True,
            ),
        )
        await h.pipeline.submit(direct_event("eileen", {"text": "我相信你，告诉我真相。"}))
        high_trust = provider.prompt()

        h.game.set_role_view(
            "garen",
            _view(
                time="第一夜",
                location="铁匠铺",
                present=["玩家", "格伦"],
                events=[
                    {
                        "id": "mill_fire",
                        "text": "磨坊起火，莉亚被困在里面。",
                        "importance": 5,
                        "entities": ["磨坊", "莉亚"],
                        "location": "磨坊",
                    }
                ],
            ),
        )
        h.game.set_role_view(
            "eileen",
            _view(
                time="第一夜",
                location="礼拜堂",
                present=["玩家", "艾琳"],
                trust=0.8,
                secret=True,
            ),
        )
        await h.pipeline.submit(direct_event("garen", {"text": "磨坊那边怎么样？"}))
        garen_prompt = provider.prompt()
        await h.pipeline.submit(direct_event("eileen", {"text": "磨坊那边怎么样？"}))
        eileen_prompt = provider.prompt()

        assert SECRET not in low_trust
        assert PUBLIC_VERSION in low_trust
        assert SECRET in high_trust
        assert "磨坊起火" in garen_prompt
        assert "磨坊起火" not in eileen_prompt
        return {
            "secret_gate": {
                "low_trust_public_only": True,
                "high_trust_reveals_secret": True,
            },
            "offscreen_isolation": {
                "garen_knows_mill_fire": True,
                "eileen_does_not": True,
            },
            "memory_records": {
                "eileen": len(store.for_role("eileen")),
                "garen": len(store.for_role("garen")),
            },
        }


async def act2_promise_gate() -> dict:
    """第 2 幕：承诺有效时揭示秘密，承诺破裂后隐藏。"""
    provider = ScriptedProvider(["我信你。", "你当众说了。"])
    async with _scenario(provider) as (h, _store):
        h.game.set_role_view(
            "eileen",
            _view(
                time="第二天",
                location="礼拜堂",
                present=["玩家", "艾琳"],
                trust=0.9,
                secret=True,
                secret_requires_promise="protect_aldric",
                promises=[
                    {
                        "id": "protect_aldric",
                        "text": "不公开揭发镇长",
                        "status": "pending",
                    }
                ],
            ),
        )
        await h.pipeline.submit(direct_event("eileen", {"text": "告诉我真相。"}))
        pending = provider.prompt()

        h.game.set_role_view(
            "eileen",
            _view(
                time="第三天",
                location="广场",
                present=["玩家", "艾琳"],
                trust=0.9,
                secret=True,
                secret_requires_promise="protect_aldric",
                promises=[
                    {
                        "id": "protect_aldric",
                        "text": "不公开揭发镇长",
                        "status": "broken",
                    }
                ],
            ),
        )
        await h.pipeline.submit(direct_event("eileen", {"text": "现在呢？"}))
        broken = provider.prompt()

        assert SECRET in pending
        assert SECRET not in broken
        return {
            "promise_pending_reveals": True,
            "promise_broken_hides": True,
        }


async def act3_summary_and_decay() -> dict:
    """第 3 幕：摘要跨时间保留，低重要度谣言衰减。"""
    provider = ScriptedProvider(["灯灭了。", "我记得那晚。"])
    beacon = {
        "id": "beacon_out",
        "text": "守夜灯熄灭，祭司死在塔里，火种失窃。",
        "importance": 5,
        "entities": ["守夜灯", "祭司", "火种"],
    }
    gossip = {
        "id": "gossip",
        "text": "薇拉说镇长最近手头很紧。",
        "importance": 2,
        "decay_per_day": 1.5,
        "entities": ["薇拉", "镇长"],
    }
    async with _scenario(provider) as (h, store):
        h.game.set_role_view(
            "eileen",
            _view(
                time="第一夜",
                location="礼拜堂",
                present=["玩家", "艾琳"],
                trust=0.8,
                time_index=0,
                events=[beacon, gossip],
            ),
        )
        await h.pipeline.submit(direct_event("eileen", {"text": "昨晚发生了什么？"}))
        summary = summarize_records(
            store,
            "eileen",
            summary_id="night1",
            game_time="第一夜",
            time_index=0,
        )
        assert summary is not None and "守夜灯熄灭" in summary.text
        first = provider.prompt()

        h.game.set_role_view(
            "eileen",
            _view(
                time="一周后",
                location="礼拜堂",
                present=["玩家", "艾琳"],
                trust=0.8,
                time_index=8,
            ),
        )
        await h.pipeline.submit(direct_event("eileen", {"text": "还记得第一夜吗？"}))
        later = provider.prompt()

        assert "薇拉说镇长" in first
        assert "守夜灯熄灭" in later and "薇拉说镇长" not in later
        return {
            "auto_summary": True,
            "summary_survives_week": True,
            "gossip_decays": True,
        }


async def act4_dead_role_memory() -> dict:
    """第 4 幕：角色退场后，关于她的记忆仍在活人与存档中。"""
    provider = ScriptedProvider(["我在塔里。", "她还在塔里。"])
    async with _scenario(provider) as (h, store):
        h.game.set_role_view(
            "eileen",
            _view(
                time="第一夜",
                location="守夜塔",
                present=["玩家", "艾琳"],
                trust=0.4,
                events=[
                    {
                        "id": "eileen_guard",
                        "text": "艾琳在塔里守着守夜灯。",
                        "importance": 5,
                        "entities": ["艾琳", "守夜灯"],
                    }
                ],
            ),
        )
        await h.pipeline.submit(direct_event("eileen", {"text": "塔里怎么样？"}))
        assert store.for_role("eileen")

        await h.pipeline.close_role("eileen", "塔里出事")
        assert store.for_role("eileen")

        h.game.set_role_view(
            "garen",
            _view(
                time="第二天",
                location="铁匠铺",
                present=["玩家", "格伦"],
                events=[
                    {
                        "id": "eileen_last_seen",
                        "text": "你记得艾琳最后守在塔里。",
                        "importance": 4,
                        "entities": ["艾琳", "塔"],
                    }
                ],
            ),
        )
        await h.pipeline.submit(direct_event("garen", {"text": "艾琳呢？"}))
        assert "艾琳最后守在塔里" in provider.prompt()
        return {
            "dead_role_memory_kept": True,
            "living_role_can_recall": True,
        }


async def act5_save_load() -> dict:
    """第 5 幕：记忆存档往返后仍能召回。"""
    summary = {
        "id": "night1_summary",
        "text": "第一夜摘要：灯灭、祭司死、火种失窃。",
        "importance": 5,
        "pinned": True,
        "time": "第一夜",
    }
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "eileen_memory.json"
        first_provider = ScriptedProvider(["灯灭了。"])
        async with _scenario(first_provider) as (h, store):
            h.game.set_role_view(
                "eileen",
                _view(
                    time="第一夜",
                    location="礼拜堂",
                    present=["玩家", "艾琳"],
                    trust=0.8,
                    summaries=[summary],
                ),
            )
            await h.pipeline.submit(direct_event("eileen", {"text": "发生了什么？"}))
            store.save(path)
        assert path.exists()

        second_provider = ScriptedProvider(["我记得。"])
        async with _scenario(
            second_provider, MemoryStore.load(path)
        ) as (h, _store):
            h.game.set_role_view(
                "eileen",
                _view(
                    time="一周后",
                    location="礼拜堂",
                    present=["玩家", "艾琳"],
                    trust=0.8,
                    time_index=8,
                ),
            )
            await h.pipeline.submit(direct_event("eileen", {"text": "还记得第一夜吗？"}))
            assert "第一夜摘要" in second_provider.prompt()
        return {
            "save_load_recall": True,
        }


async def run() -> dict:
    """依次运行灰港五幕信息行为演示。"""
    return {
        "act1": await act1_secret_and_offscreen(),
        "act2": await act2_promise_gate(),
        "act3": await act3_summary_and_decay(),
        "act4": await act4_dead_role_memory(),
        "act5": await act5_save_load(),
        "note": "五幕信息行为全部由 role memory 能力包提供；未调用真实模型",
    }
