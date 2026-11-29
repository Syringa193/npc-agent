"""灰港短故事：一份私有证词如何在黎明公议中点亮守夜灯。"""

import asyncio
import json
import re
import tempfile

from conversation.extension.meeting import (
    MeetingActCommitted,
    MeetingLimits,
    MeetingPolicy,
    MeetingRequest,
    MeetingRuntime,
    MeetingTurn,
)
from conversation.role.types import LLMRequest, LLMResponse

from tests.support.harness import build

TITLE = "黎明前的证词"
COUNCIL_TOPIC = "熄灯后的钥匙会审"
BOAT_TOPIC = "酒馆的撤退船"
DAWN_TOPIC = "黎明公议：守夜灯与城门"
COUNCIL_ID = "greyhaven:key-council"
BOAT_ID = "greyhaven:last-boat"
DAWN_ID = "greyhaven:dawn-hearing"

PRIVATE_WITNESS = "我亲眼看见镇长把塔钥匙交给了塞拉斯"
GATE_LOG = "日志是我改的：奥德里克给塞拉斯开了门"
PUBLIC_FORGED_KEY = "塞拉斯扣着莉亚，逼我伪造了塔钥匙"
PUBLIC_LOG_DEMAND = "把城门日志原封不动拿来"
PUBLIC_EVIDENCE = "托马斯的证词和日志互证"
PUBLIC_REPAIR = "灯架我也能修"
CONFESSION = "火种是我卖的"

ROLE_NAMES = {
    "奥德里克": "aldric",
    "玛拉": "mara",
    "艾琳": "eileen",
    "格伦": "garen",
    "托马斯": "thomas",
    "薇拉": "vera",
    "罗伊": "roy",
}


class BeaconCouncilPolicy:
    """让证词、保密请求与黎明证据决定谁还能继续发言。"""

    def __init__(self, world: dict) -> None:
        """保存外部宿主掌握的听证状态。"""
        self.world = world

    def eligible(self, view, role_id: str) -> bool:
        """只在有人要求查日志或宿主批准听证后放行关键证人。"""
        attempted = view.snapshot.attempted
        if view.snapshot.topic == COUNCIL_TOPIC:
            if role_id == "thomas":
                return "mara" in attempted
            if role_id == "garen":
                return "eileen" in attempted
        if view.snapshot.topic == DAWN_TOPIC and role_id == "aldric":
            return bool(self.world.get("dawn_evidence"))
        return True

    def floor(self, view, candidates: tuple[str, ...]) -> MeetingTurn | None:
        """按人物意图安排公开指控、耳语供词与最后陈述。"""
        if view.snapshot.topic == COUNCIL_TOPIC:
            order = ("aldric", "eileen", "garen", "mara", "thomas")
        elif view.snapshot.topic == DAWN_TOPIC:
            order = ("mara", "eileen", "garen", "thomas", "aldric")
        else:
            order = ("vera", "roy")
        for role_id in order:
            if role_id not in candidates:
                continue
            members = view.snapshot.members
            if view.snapshot.topic == COUNCIL_TOPIC and role_id == "eileen":
                return MeetingTurn(role_id, ("eileen", "garen"), ("eileen", "garen"))
            if view.snapshot.topic == COUNCIL_TOPIC and role_id == "thomas":
                return MeetingTurn(role_id, members, members)
            return MeetingTurn(role_id, members, members)
        return None

    def termination(self, view) -> str | None:
        """在关键证词或镇长最后陈述后结束对应会议。"""
        if view.snapshot.topic == COUNCIL_TOPIC and "thomas" in view.snapshot.attempted:
            return "gate_log_testimony_taken"
        if view.snapshot.topic == DAWN_TOPIC and "aldric" in view.snapshot.attempted:
            return "dawn_testimony_complete"
        if view.snapshot.topic == BOAT_TOPIC and "roy" in view.snapshot.attempted:
            return "boat_choice_made"
        return None


class StoryProvider:
    """根据主题、角色卡和实际收到的证词选择离线台词。"""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """把当前上下文映射为一场戏中的一句台词。"""
        content = "\n".join(message.content for message in request.messages)
        topic_match = re.search(r"会议主题：([^\n]+)", content)
        topic = topic_match.group(1) if topic_match else ""
        payload = self._line_for(topic, content)
        return LLMResponse(text=json.dumps(payload, ensure_ascii=False))

    def _line_for(self, topic: str, content: str) -> dict:
        """按角色与已知信息挑选台词。"""
        role_id = self._role_id(content)
        if topic == COUNCIL_TOPIC:
            return self._council_line(role_id, content)
        if topic == DAWN_TOPIC:
            return self._dawn_line(role_id, content)
        if topic == BOAT_TOPIC:
            return self._boat_line(role_id)
        raise ValueError(f"故事没有为主题准备台词：{topic}")

    def _role_id(self, content: str) -> str:
        """从公开角色卡上下文识别本次发言者。"""
        for name, role_id in ROLE_NAMES.items():
            if f"名字：{name}" in content:
                return role_id
        raise ValueError("角色卡中找不到已知的灰港角色")

    def _council_line(self, role_id: str, content: str) -> dict:
        """演出第一场会议：隐瞒、耳语、钥匙与日志。"""
        if role_id == "aldric":
            say = "证据上桌前谁也不许指控；先守住城门，火种的事等黎明。"
        elif role_id == "eileen":
            say = f"格伦，我只告诉你：{PRIVATE_WITNESS}。求你别说是我说的。"
        elif role_id == "garen":
            if PRIVATE_WITNESS not in content:
                return {"version": 1, "say": "没有真凭实据，我不替任何人定罪。", "actions": []}
            say = f"那我得认：{PUBLIC_FORGED_KEY}；新刮痕配得上我打的齿。"
        elif role_id == "mara":
            say = "格伦开口了。把城门日志原封不动拿来；改过一行的人单独交代。"
        elif role_id == "thomas":
            say = f"玛拉，请向众人展示：{GATE_LOG}，还让我抹去他的印章。"
        else:
            raise ValueError(f"钥匙会审没有安排 {role_id} 的台词")
        return {"version": 1, "say": say, "actions": []}

    def _dawn_line(self, role_id: str, content: str) -> dict:
        """演出黎明公议：私有信息被公开，镇长必须作答。"""
        if role_id == "mara":
            if GATE_LOG not in content:
                return {"version": 1, "say": "没有日志原件，这场公议什么也证明不了。", "actions": []}
            say = f"{PUBLIC_EVIDENCE}：镇长开了门。现在全城必须知道谁能守住塔。"
        elif role_id == "eileen":
            say = f"我不再隐瞒：{PRIVATE_WITNESS}。艾琳愿意在塔前作证。"
        elif role_id == "garen":
            say = "钥匙的齿是我打的，灯架我也能修。可莉亚还在塞拉斯手里，先救她。"
        elif role_id == "thomas":
            say = "日志原件交给玛拉。我有罪，但这一次我不再替任何人改字。"
        elif role_id == "aldric":
            if PUBLIC_EVIDENCE not in content or PRIVATE_WITNESS not in content:
                return {"version": 1, "say": "几句传闻不能定镇长的罪。", "actions": []}
            say = "你们赢了。火种是我卖的；先救莉亚，再让我接受审判。"
        else:
            raise ValueError(f"黎明公议没有安排 {role_id} 的台词")
        return {"version": 1, "say": say, "actions": []}

    def _boat_line(self, role_id: str) -> dict:
        """演出被高优先级听证压后的酒馆撤退争执。"""
        if role_id == "vera":
            say = "罗伊，今晚的船只带走付钱的人；你守不住门，就别指望我留舱。"
        elif role_id == "roy":
            say = "我离开岗位，是因为有人拿了镇长的令。让我作证，我就上船。"
        else:
            raise ValueError(f"撤退船没有安排 {role_id} 的台词")
        return {"version": 1, "say": say, "actions": []}


def _history_texts(pipeline, role_id: str) -> str:
    """通过公开历史查询拼接角色实际知道的内容。"""
    return "\n".join(
        str(entry.payload.get("text", ""))
        for entry in pipeline.get_role_history(role_id)
        if entry.kind in {"observation", "dialogue"}
    )


def _act_summaries(snapshot) -> list[dict]:
    """把会议快照转换为可 JSON 序列化的故事记录。"""
    return [
        {
            "speaker": act.speaker_id,
            "say": act.say,
            "audience": list(act.audience),
            "visible_to": list(act.visible_to),
        }
        for act in snapshot.acts
    ]


async def run() -> dict:
    """运行灰港两日短故事并验收人物选择、知识边界与后果。"""
    world = {"dawn_evidence": False, "host_decision": "pending"}
    with tempfile.TemporaryDirectory() as directory:
        harness = await build(
            StoryProvider(),
            save_dir=directory,
            content_dir="tests/content/greyhaven",
            runtime_cls=MeetingRuntime,
        )
        policy = BeaconCouncilPolicy(world)
        harness.pipeline.runtime.register_meeting_policy(
            "beacon_council",
            MeetingPolicy(
                eligibility=policy.eligible,
                floor=policy.floor,
                termination=policy.termination,
            ),
        )
        harness.pipeline.runtime.register_meeting_policy(
            "last_boat",
            MeetingPolicy(
                eligibility=policy.eligible,
                floor=policy.floor,
                termination=policy.termination,
            ),
        )
        committed = []
        host_decisions = []

        def record_act(event: MeetingActCommitted) -> None:
            """记录实际取得话轮的顺序，供宿主判断会议优先级。"""
            committed.append(event.act)

        async def decide_edge(event: MeetingActCommitted) -> None:
            """宿主在私有证词出现后决定让守门人避开镇长作证。"""
            if event.act.meeting_id != COUNCIL_ID or event.act.speaker_id != "eileen":
                return
            await harness.pipeline.runtime.cut_meeting_edge(
                COUNCIL_ID,
                "thomas",
                "aldric",
                "宿主决定：证人需要避开镇长作证",
            )
            host_decisions.append(
                {
                    "meeting_id": COUNCIL_ID,
                    "source": "thomas",
                    "target": "aldric",
                    "cut": True,
                    "approved": True,
                    "reason": "宿主在私有证词后决定保密",
                }
            )

        harness.events.on_event(MeetingActCommitted, record_act)
        harness.events.on_event(MeetingActCommitted, decide_edge)
        try:
            council, boat = await asyncio.gather(
                harness.pipeline.submit(
                    MeetingRequest(
                        ("aldric", "eileen", "garen", "mara", "thomas"),
                        COUNCIL_TOPIC,
                        COUNCIL_ID,
                        limits=MeetingLimits(max_rounds=1, timeout_seconds=10),
                        priority=90,
                        policy="beacon_council",
                    )
                ),
                harness.pipeline.submit(
                    MeetingRequest(
                        ("vera", "roy"),
                        BOAT_TOPIC,
                        BOAT_ID,
                        limits=MeetingLimits(max_rounds=1, timeout_seconds=10),
                        priority=10,
                        policy="last_boat",
                    )
                ),
            )
            assert council.status == "completed", council
            assert boat.status == "completed", boat
            assert [act.speaker_id for act in council.acts] == [
                "aldric",
                "eileen",
                "garen",
                "mara",
                "thomas",
            ]
            assert committed[0].meeting_id == COUNCIL_ID, committed[0]
            assert len(host_decisions) == 1 and host_decisions[0]["approved"]

            aldric_before = _history_texts(harness.pipeline, "aldric")
            garen_before = _history_texts(harness.pipeline, "garen")
            mara_before = _history_texts(harness.pipeline, "mara")
            assert PRIVATE_WITNESS not in aldric_before
            assert GATE_LOG not in aldric_before
            assert PRIVATE_WITNESS in garen_before
            assert PUBLIC_FORGED_KEY in aldric_before
            assert PUBLIC_LOG_DEMAND in aldric_before
            assert GATE_LOG in mara_before

            world["dawn_evidence"] = True
            world["host_decision"] = "public_hearing"
            dawn = await harness.pipeline.submit(
                MeetingRequest(
                    ("aldric", "eileen", "garen", "mara", "thomas"),
                    DAWN_TOPIC,
                    DAWN_ID,
                    limits=MeetingLimits(max_rounds=1, timeout_seconds=10),
                    priority=90,
                    policy="beacon_council",
                )
            )
            assert dawn.status == "completed", dawn
            assert [act.speaker_id for act in dawn.acts] == [
                "mara",
                "eileen",
                "garen",
                "thomas",
                "aldric",
            ]
            assert PUBLIC_EVIDENCE in dawn.acts[0].say
            assert PRIVATE_WITNESS in dawn.acts[1].say
            assert PUBLIC_REPAIR in dawn.acts[2].say
            assert CONFESSION in dawn.acts[-1].say

            aldric_after = _history_texts(harness.pipeline, "aldric")
            eileen_after = _history_texts(harness.pipeline, "eileen")
            garen_after = _history_texts(harness.pipeline, "garen")
            assert PRIVATE_WITNESS in aldric_after
            assert GATE_LOG not in aldric_after
            assert GATE_LOG in eileen_after
            assert GATE_LOG in garen_after

            world["consequence"] = (
                "玛拉接管城门，奥德里克等待审判；罗伊留港作证，格伦得以修灯，"
                "但莉亚仍未获救。"
            )
            return {
                "title": TITLE,
                "status": "passed",
                "host_decision": world["host_decision"],
                "consequence": world["consequence"],
                "priority_order": [COUNCIL_ID, BOAT_ID],
                "edge_decisions": host_decisions,
                "meetings": [
                    {
                        "meeting_id": snapshot.meeting_id,
                        "topic": snapshot.topic,
                        "status": snapshot.status,
                        "reason": snapshot.reason,
                        "acts": _act_summaries(snapshot),
                    }
                    for snapshot in (council, boat, dawn)
                ],
                "knowledge": {
                    "garen_heard_private_witness": True,
                    "council_heard_gate_log": True,
                    "aldric_did_not_hear_private_log": True,
                    "witness_became_public_at_dawn": True,
                },
            }
        finally:
            await harness.pipeline.close()


def main() -> None:
    """直接运行故事并打印可序列化验收摘要。"""
    print(json.dumps(asyncio.run(run()), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
