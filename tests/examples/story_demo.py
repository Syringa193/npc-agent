"""开发者视角的三幕剧情 demo：只用 GameSession 高层动词驱动故事。

用法（在仓库根目录）：
    python -m tests.examples.story_demo

演示内容：
- announce 广播环境变化；tell/ask 面向单个角色；
- say 投递外部剧本台词，ask/speak 生成台词并受 max_depth 控制；
- speech_activation 决定听众只听、可回或必须回；
- InteractionResult.changes 读取模型角色更新与被写入边界拒绝的字段；
- 注册自定义 action（confess）作为剧情分支信号，而不是拿表情当协议。

全离线，不调用真实模型。
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from conversation.actions import DataclassActionCodec, Emote, Say
from conversation.role.context.builder import ContextBuilder
from conversation.role.context.sources import dialogue_sources
from conversation.role.store.record_store import MemoryRecordStore
from conversation.role.types import LLMRequest, LLMResponse, RoleCard
from conversation.types import Activation, GameView
from inbound import BroadcastAdapter
from outbound.output_port import ActionResult
from pipeline import GameSession, InteractionResult, build_game_session


ROLE_NAMES = {"mira": "米拉", "bran": "布兰", "oren": "奥伦"}


@dataclass(frozen=True)
class Confess:
    """自定义剧情动作：角色承认一件事与细节。"""

    detail: str = ""


class StoryGame:
    """游戏侧替身：角色视图、动作执行与输出记录。"""

    def __init__(self) -> None:
        """初始化世界快照与输出日志。"""
        self.transcript: list[tuple[str, object]] = []
        self.state = {"act": 1, "time": "黄昏", "location": "灰石镇广场"}

    def get_role_view(self, role_id: str) -> GameView:
        """返回角色当前已知的场景视图。"""
        return GameView(
            role_id,
            {
                "act": self.state["act"],
                "time": self.state["time"],
                "location": self.state["location"],
            },
        )

    async def execute(self, role_id: str, action):
        """执行台词/动作并记录顺序。"""
        self.transcript.append((role_id, action))
        return ActionResult(True)


class StoryProvider:
    """确定性剧情策略：按角色与上下文给出台词、动作与角色更新。"""

    def __init__(self) -> None:
        """初始化模型调用计数。"""
        self.calls = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """生成合法 JSON；台词与动作由角色与最近上下文决定。"""
        self.calls += 1
        system = "\n".join(
            message.content
            for message in request.messages
            if message.role == "system"
        )
        user = next(
            (
                message.content
                for message in reversed(request.messages)
                if message.role == "user"
            ),
            "",
        )
        history = "\n".join(message.content for message in request.messages)
        role = next(
            (name for name in ROLE_NAMES.values() if name in system),
            "",
        )
        payload: dict = {"say": None, "actions": []}
        if role == "米拉":
            if "鞋" in user:
                payload = {
                    "say": "鞋在磨坊后门……他真的出事了。",
                    "actions": [],
                    "role_updates": [
                        {
                            "field": "card",
                            "value": {"data": {"mood": "determined"}},
                        },
                        {
                            "field": "configs",
                            "value": {"private": {"mood": "determined"}},
                        },
                    ],
                }
            elif "告诉布兰" in history:
                payload = {
                    "say": "磨坊后门有一只小鞋，去告诉布兰。",
                    "actions": [],
                }
            elif "磨坊" in user:
                payload = {
                    "say": "磨坊后门有一只小鞋，我认得。",
                    "actions": [],
                }
            else:
                payload = {
                    "say": "我只想守住这间旅店，但孩子要紧。",
                    "actions": [],
                }
        elif role == "布兰":
            if '"source_id": "mira"' in history:
                payload = {
                    "say": "米拉亲眼看到的？那我去磨坊后门查。",
                    "actions": [{"type": "emote", "name": "nod"}],
                }
            elif "磨坊" in history:
                payload = {
                    "say": "磨坊后门有新的车辙，还有一只小鞋。",
                    "actions": [],
                }
            else:
                payload = {"say": "镇上的事我会按规矩办。", "actions": []}
        elif role == "奥伦":
            if "证据" in user:
                payload = {
                    "say": "……好吧，药是假的，我只想赚够路费。",
                    "actions": [
                        {"type": "confess", "detail": "药是假的"}
                    ],
                }
            elif "药" in user:
                payload = {
                    "say": "那只是普通草药，别听人乱说。",
                    "actions": [{"type": "emote", "name": "shrug"}],
                }
            else:
                payload = {"say": "我得赶路了。", "actions": []}
        return LLMResponse(
            text=json.dumps(payload, ensure_ascii=False), model="story"
        )


def show_change(change) -> None:
    """打印一条角色变更摘要。"""
    if change.accepted:
        print(f"  [角色变更] {change.field} 已提交")
        return
    print(
        f"  [角色变更] {change.field} 被拒绝（{change.reason}）"
    )


async def build_session() -> tuple[GameSession, StoryGame, StoryProvider]:
    """装配三角色标准会话，并注册剧情用的 confess 动作。"""
    game = StoryGame()
    provider = StoryProvider()
    builder = ContextBuilder()
    for contributor in dialogue_sources(
        "灰石镇：一座靠磨坊和旅店活着的边境小镇。"
    ):
        builder.register(contributor)
    session = build_game_session(
        adapter=game,
        input_adapter=BroadcastAdapter(lambda event: []),
        llm_provider=provider,
        context_builder=builder,
        record_store=MemoryRecordStore(),
        preset="standard",
        max_concurrent_turns=2,
    )
    session.make_api().register_action(
        "confess", DataclassActionCodec(Confess)
    )
    cards = {
        "mira": RoleCard(
            "mira",
            "米拉",
            "务实、护短，把旅店当成最后的安全感。",
            goals=("守住旅店",),
            secrets=("夜里看见商队往磨坊搬箱子。",),
        ),
        "bran": RoleCard(
            "bran", "布兰", "谨慎、守规矩的镇卫。", goals=("维持秩序",)
        ),
        "oren": RoleCard(
            "oren",
            "奥伦",
            "圆滑、怕事的外地商人。",
            goals=("尽快离开灰石镇",),
            secrets=("卖的是假药。",),
        ),
    }
    for card in cards.values():
        await session.open_role(card)
    await session.connect("mira", "bran")
    return session, game, provider


def note_line(who: str, text: str) -> None:
    """打印一条带角色名的剧情台词。"""
    print(f"{ROLE_NAMES.get(who, who)}：{text}")


async def run_story() -> None:
    """运行三幕剧情并打印输出层与角色变化。"""
    session, game, provider = await build_session()

    # 第一幕：环境广播 + 玩家询问。max_depth=0 让玩家对话不自动扩散给旁人。
    game.state.update({"act": 1, "time": "黄昏"})
    await session.announce(
        "黄昏时，铁匠的孩子托马斯在磨坊附近失踪了。",
        roles=["mira", "bran"],
        activation=Activation.NEVER,
    )
    first = await session.ask("mira", "你最后一次见到托马斯是什么时候？", max_depth=0)
    note_line("mira", first.say)

    # 第二幕：剧本台词直投布兰；布兰必须回应，但回应不再扩散。
    await session.say(
        "mira",
        "bran",
        "托马斯最后出现在磨坊后门。",
        activation=Activation.FORCE,
        max_depth=0,
    )
    print("米拉（剧本台词）：托马斯最后出现在磨坊后门。")

    # 生成式 NPC 对话：只走一层，米拉说给布兰，布兰回一句后停止。
    generated = await session.speak(
        "mira",
        note="把孩子最后出现在磨坊后门的事告诉布兰。",
        audience=["bran"],
        max_depth=1,
        speech_activation=Activation.FORCE,
    )
    note_line("mira", generated.say)
    await session.wait_idle()

    # 第三幕：调查、模型角色状态变化与自定义动作分支。
    found = await session.ask("bran", "磨坊里有什么？", max_depth=0)
    note_line("bran", found.say)
    learned = await session.ask(
        "mira", "我们在磨坊找到了托马斯的鞋。", max_depth=0
    )
    note_line("mira", learned.say)
    for change in learned.changes:
        show_change(change)
    session.update_role_card(
        "mira",
        {"goals": ("找到托马斯", "守住旅店"), "persona": "焦急但坚决"},
    )
    print("米拉新目标:", session.get_role_view("mira").card.goals)

    # 自定义 action 作为可读的剧情分支，而不是拿表情当协议。
    deny = await session.ask("oren", "你箱子里的药是什么？", max_depth=0)
    note_line("oren", deny.say)
    denied = any(
        isinstance(action, Emote) and action.name == "shrug"
        for action in (deny.turn.executed if deny.turn else [])
    )
    print("奥伦是否在否认:", denied)
    confess = await session.ask(
        "oren", "这是你卖假药的证据。", max_depth=0
    )
    note_line("oren", confess.say)
    confessed = any(
        isinstance(action, Confess)
        for action in (confess.turn.executed if confess.turn else [])
    )
    print("奥伦是否承认:", confessed)
    session.update_role_card(
        "oren", {"goals": ("离开灰石镇",), "persona": "崩溃的商人"}
    )

    # 尾声：环境广播 + 旁白（剧本式，不经过输出层）。
    game.state.update({"act": 3, "time": "深夜"})
    await session.announce(
        "孩子在磨坊地下室被找到，镇子恢复了平静。",
        roles=None,
        activation=Activation.NEVER,
    )
    await session.say(
        "",
        None,
        "深夜，灰石镇的灯火重新亮起。",
        history={
            "event_kind": "world_event",
            "modality": "system",
            "relation": "observer",
        },
    )
    print("旁白（剧本）：深夜，灰石镇的灯火重新亮起。")
    await session.wait_idle()

    print("\n=== 输出层收到的生成式输出 ===")
    for role_id, action in game.transcript:
        if isinstance(action, Say):
            print(f"{ROLE_NAMES.get(role_id, role_id)}（输出）: {action.text}")
        else:
            print(f"{ROLE_NAMES.get(role_id, role_id)}（动作）: {action}")
    print(f"\n模型调用次数: {provider.calls}")
    await session.stop()


def main() -> None:
    """同步入口。"""
    import asyncio

    asyncio.run(run_story())


if __name__ == "__main__":
    main()
