"""灰港五幕完整链路：游戏状态 → 感知 → runtime → memory → 输出 → 游戏状态。

不是测试夹具的“手写视图”版本，而是游戏侧自己的 director：
- GreyhavenGame 实现 GameInputPort / GameOutputPort，持有世界真相、角色位置、
  关系、情绪、目标、秘密、证据、事件和摘要；
- GreyhavenDirector 负责把玩家输入、公开事件和离屏事件转成节点 Effect，
  再交给 Pipeline；
- GreyhavenPolicyProvider 是一个确定性的“行为策略”，根据上下文里的记忆/
  秘密决定台词和动作，用来验证输出确实会反过来改变游戏状态。

全离线，不调用真实模型。
"""

from __future__ import annotations

import copy
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from conversation.role.context.builder import ContextBuilder
from conversation.role.context.compaction import compact_characters
from conversation.role.context.sources import dialogue_sources
from conversation.role.store.record_store import JsonRecordStore
from conversation.types import GameView
from tests.support.memory import MemoryContributor, MemoryStore
from inbound import EngineEvent, direct_event
from pipeline import Pipeline, install_preset
from tests.support.assets import (
    load_role_cards,
    load_role_configs,
    load_world,
)
from conversation.actions import Say
from outbound.output_port import ActionResult
from conversation.actions import Emote, MoveTo
from conversation.role.types import LLMRequest, LLMResponse
from conversation.types import Activation, Effect

STORY = Path(__file__).resolve().parent.parent / "content" / "greyhaven"
SECRET = "我看见镇长把塔钥匙交给了塞拉斯。"
PUBLIC_VERSION = "我什么都没看见。"


class GreyhavenGame:
    """灰港的游戏侧：世界真相、角色知识、位置、关系、事件与输出。"""

    def __init__(self, role_names: dict[str, str], world: dict[str, Any]) -> None:
        """初始化世界真相、角色知识、位置与关系。"""
        self.role_names = dict(role_names)
        self.received: list[tuple[str, Any]] = []
        initial = world.get("initial_state", {})
        self.state: dict[str, Any] = {
            "act": 1,
            "time": "长夜祭深夜",
            "time_index": 0.0,
            "player_location": "square",
            "locations": list(
                initial.get(
                    "locations",
                    [
                        "gate",
                        "square",
                        "chapel",
                        "smithy",
                        "tavern",
                        "mill",
                        "tower",
                    ],
                )
            ),
            "role_locations": {
                role_id: initial.get("role_locations", {}).get(
                    role_id, "square"
                )
                for role_id in self.role_names
            },
            "flags": {
                "beacon_lit": False,
                "mill_fire": False,
                "lea_alive": None,
                "lea_found": False,
                "aldric_exposed": False,
                "public_stance": "neutral",
                "promise_protect_aldric": False,
                "promise_immunity_vera": False,
                "roy_detained": False,
                "documents_burned": False,
                "ember_moved": False,
                "trial_held": False,
                "aldric_confessed": False,
                "silas_exposed": False,
                "silas_deal": False,
                "silas_defeated": False,
                "silas_escaped": False,
                "silas_alerted": False,
                "tunnel_known": False,
                "hostage": False,
                "roy_leaked": False,
                "player_discredited": False,
                "gate_held": False,
                "town_saved": False,
                "roy_dead": False,
                "garen_dead": False,
                "thomas_dead": False,
                "eileen_dead": False,
                "vera_helped": False,
                "civilians_saved": False,
                "eileen_ritual_ok": False,
                "garen_repair_ok": False,
                "player_front": "",
            },
            "player_evidence": [],
            "dead": [],
            "assignments": {},
            "epilogue": {},
            "relationships": {
                "eileen": {"player": {"trust": 0.4, "warmth": 0.3, "fear": 0.4}},
                "garen": {"player": {"trust": 0.3, "warmth": 0.2, "fear": 0.2}},
                "thomas": {"player": {"trust": 0.2, "warmth": 0.2, "fear": 0.6}},
                "vera": {"player": {"trust": 0.4, "warmth": 0.4, "fear": 0.2}},
                "aldric": {"player": {"trust": 0.3, "warmth": 0.3, "fear": 0.3}},
                "mara": {"player": {"trust": 0.4, "warmth": 0.2, "fear": 0.1}},
                "silas": {"player": {"trust": 0.1, "warmth": 0.2, "fear": 0.0}},
                "roy": {"player": {"trust": 0.3, "warmth": 0.2, "fear": 0.3}},
                "lea": {"player": {"trust": 0.5, "warmth": 0.4, "fear": 0.5}},
            },
            "moods": {
                "eileen": {"emotion": "恐惧", "intensity": 0.8, "cause": "塔里的尸体"},
                "garen": {"emotion": "焦虑", "intensity": 0.7, "cause": "莉亚失踪"},
                "thomas": {"emotion": "愧疚", "intensity": 0.6, "cause": "日志的事"},
                "vera": {"emotion": "戒备", "intensity": 0.5, "cause": "塞拉斯的交易"},
                "aldric": {"emotion": "愧疚", "intensity": 0.7, "cause": "与塞拉斯的交易"},
                "mara": {"emotion": "警觉", "intensity": 0.7, "cause": "城门与失踪案"},
                "silas": {"emotion": "自信", "intensity": 0.6, "cause": "火种即将到手"},
                "roy": {"emotion": "愧疚", "intensity": 0.7, "cause": "擅离岗位"},
                "lea": {"emotion": "恐惧", "intensity": 0.8, "cause": "被关在磨坊"},
            },
            "goals": {
                "eileen": ["保护镇长", "重燃守夜灯"],
                "garen": ["找到莉亚"],
                "thomas": ["别被发现"],
                "vera": ["保住酒馆"],
                "aldric": ["保住灰港镇", "掩盖与塞拉斯的交易"],
                "mara": ["守住城门", "查明火种失窃的真相"],
                "silas": ["拿到晨星火种", "打开雾潮封印"],
                "roy": ["弥补自己的过失"],
                "lea": ["回到父亲身边"],
            },
            "promises": {role_id: [] for role_id in self.role_names},
            "evidence": {role_id: [] for role_id in self.role_names},
            "secrets": {
                "eileen": [
                    {
                        "id": "eileen_saw_aldric",
                        "text": SECRET,
                        "public_version": PUBLIC_VERSION,
                        "min_trust": 0.7,
                        "requires_promise": "protect_aldric",
                    }
                ],
                "garen": [
                    {
                        "id": "garen_forged_key",
                        "text": "塞拉斯抓了莉亚，逼我伪造了塔钥匙。",
                        "public_version": "我只是个铁匠。",
                        "min_trust": 0.6,
                    }
                ],
                "thomas": [
                    {
                        "id": "thomas_gate_log",
                        "text": "我收了钱放塞拉斯的船进港，还改了日志。",
                        "public_version": "那晚我睡着了。",
                        "min_trust": 0.7,
                    }
                ],
                "vera": [
                    {
                        "id": "vera_broker",
                        "text": "我为镇长和塞拉斯牵了线，收了佣金。",
                        "public_version": "我只是个开酒馆的。",
                        "min_trust": 0.6,
                    }
                ],
                "aldric": [
                    {
                        "id": "aldric_deal",
                        "text": "我把晨星火种卖给了塞拉斯，想换一笔撤离的钱。",
                        "public_version": "这是为了镇子。",
                        "min_trust": 0.8,
                    }
                ],
                "mara": [
                    {
                        "id": "mara_suspects",
                        "text": "我一直怀疑镇长，但没有证据。",
                        "public_version": "我只相信证据。",
                        "min_trust": 0.7,
                    }
                ],
                "silas": [
                    {
                        "id": "silas_cult",
                        "text": "我是雾潮另一侧的人，火种能打开封印。",
                        "public_version": "我只是个商人。",
                        "requires_evidence": ("silas_caught",),
                    }
                ],
                "roy": [
                    {
                        "id": "roy_left_post",
                        "text": "镇长让我离开岗位，我照做了。",
                        "public_version": "我什么都不知道。",
                        "min_trust": 0.6,
                    }
                ],
                "lea": [
                    {
                        "id": "lea_saw_ember",
                        "text": "我看见塞拉斯把火种藏在磨坊地窖。",
                        "public_version": "我只想回家。",
                        "min_trust": 0.5,
                        "requires_evidence": ("lea_rescued",),
                    }
                ],
            },
            "events": {role_id: [] for role_id in self.role_names},
            "summaries": {role_id: [] for role_id in self.role_names},
        }
        self.world_lore = world.get("lore", "")

    # -- GameInputPort -------------------------------------------------
    def get_world_state(self) -> dict[str, Any]:
        """返回深拷贝的世界真实状态。"""
        return copy.deepcopy(self.state)

    def get_memory_view(self, role_id: str) -> dict[str, Any]:
        """返回记忆模块需要的完整私有状态上下文。"""
        location = self.state["role_locations"].get(role_id, "")
        return {
            "time": self.state["time"],
            "time_index": self.state["time_index"],
            "location": location,
            "present_roles": self.present_names(role_id),
            "relationships": copy.deepcopy(
                self.state["relationships"].get(role_id, {})
            ),
            "mood": copy.deepcopy(self.state["moods"].get(role_id, {})),
            "goals": list(self.state["goals"].get(role_id, [])),
            "promises": copy.deepcopy(self.state["promises"].get(role_id, [])),
            "evidence": list(self.state["evidence"].get(role_id, [])),
            "secrets": copy.deepcopy(self.state["secrets"].get(role_id, [])),
            "events": copy.deepcopy(self.state["events"].get(role_id, [])),
            "summaries": copy.deepcopy(self.state["summaries"].get(role_id, [])),
        }

    def get_role_view(self, role_id: str) -> GameView:
        """构造角色可见的状态快照，不泄漏私有记忆槽。"""
        location = self.state["role_locations"].get(role_id, "")
        memory = self.get_memory_view(role_id)
        visible = {
            key: value
            for key, value in memory.items()
            if key not in {"secrets", "events", "summaries"}
        }
        return GameView(
            role_id,
            {
                "time_of_day": self.state["time"],
                "player_location": self.state["player_location"],
                "my_location": location,
                **visible,
            },
        )

    # -- GameOutputPort ------------------------------------------------
    async def execute(self, role_id: str, action: Any) -> ActionResult:
        """执行动作并返回带原因的结构化回执。"""
        if isinstance(action, Say):
            self.received.append((role_id, action))
            return ActionResult(True)
        if isinstance(action, Emote):
            self.received.append((role_id, action))
            return ActionResult(True)
        if isinstance(action, MoveTo):
            if action.target not in self.state["locations"]:
                return ActionResult(False, "invalid_target")
            self.state["role_locations"][role_id] = action.target
            self.received.append((role_id, action))
            return ActionResult(True)
        return ActionResult(False, "unsupported_action")

    # -- 游戏侧状态操作 ------------------------------------------------
    def move_player(self, location: str) -> None:
        """把玩家移动到合法地点。"""
        if location in self.state["locations"]:
            self.state["player_location"] = location

    def role_location(self, role_id: str) -> str:
        """返回角色当前位置。"""
        return self.state["role_locations"].get(role_id, "")

    def _is_visible(self, role_id: str) -> bool:
        """判断角色是否能被其他角色感知。"""
        if role_id in self.state["dead"]:
            return False
        if role_id == "lea" and not self.state["flags"]["lea_found"]:
            return False
        return True

    def role_ids_at(self, location: str) -> list[str]:
        """返回某地点内可见角色的排序 id。"""
        return sorted(
            role_id
            for role_id, where in self.state["role_locations"].items()
            if where == location and self._is_visible(role_id)
        )

    def present_names(self, role_id: str) -> list[str]:
        """构造角色眼中"在场者"名单。"""
        location = self.role_location(role_id)
        names = [self.role_names[role_id]]
        if self.state["player_location"] == location:
            names.insert(0, "玩家")
        names.extend(
            self.role_names[other]
            for other in self.role_ids_at(location)
            if other != role_id
        )
        return names

    def record_event(
        self,
        role_id: str,
        *,
        event_id: str,
        text: str,
        importance: int = 3,
        entities: tuple[str, ...] = (),
        location: str = "",
        source: str = "witnessed",
        confidence: float = 1.0,
        audience: tuple[str, ...] | None = None,
        kind: str = "perception",
        decay_per_day: float = 0.0,
        pinned: bool = False,
    ) -> None:
        """向角色记忆写入一条去重事件。"""
        events = self.state["events"].setdefault(role_id, [])
        if any(event.get("id") == event_id for event in events):
            return
        events.append(
            {
                "id": event_id,
                "kind": kind,
                "text": text,
                "importance": importance,
                "entities": list(entities),
                "location": location or self.role_location(role_id),
                "source": source,
                "confidence": confidence,
                "audience": list(
                    audience
                    if audience is not None
                    else self.present_names(role_id)
                ),
                "decay_per_day": decay_per_day,
                "pinned": pinned,
                "time": self.state["time"],
                "time_index": self.state["time_index"],
            }
        )

    def record_summary(self, role_id: str, summary_id: str, text: str) -> None:
        """向角色记忆写入一条去重摘要。"""
        summaries = self.state["summaries"].setdefault(role_id, [])
        if any(item.get("id") == summary_id for item in summaries):
            return
        summaries.append(
            {
                "id": summary_id,
                "text": text,
                "importance": 5,
                "pinned": True,
                "time": self.state["time"],
                "time_index": self.state["time_index"],
            }
        )

    def set_relationship(self, role_id: str, target: str, **values: Any) -> None:
        """合并角色对目标的关系数值。"""
        self.state["relationships"].setdefault(role_id, {}).setdefault(
            target, {}
        ).update(values)

    def set_mood(self, role_id: str, **mood: Any) -> None:
        """替换角色当前情绪。"""
        self.state["moods"][role_id] = mood

    def add_evidence(self, role_id: str | None, item: str) -> None:
        """把证据加入玩家或角色的证据列表。"""
        if role_id is None:
            if item not in self.state["player_evidence"]:
                self.state["player_evidence"].append(item)
            return
        evidence = self.state["evidence"].setdefault(role_id, [])
        if item not in evidence:
            evidence.append(item)

    def add_promise(
        self,
        role_id: str,
        *,
        promise_id: str,
        text: str,
        target: str = "player",
        status: str = "pending",
    ) -> None:
        """向角色写入一条去重承诺。"""
        promises = self.state["promises"].setdefault(role_id, [])
        if any(item.get("id") == promise_id for item in promises):
            return
        promises.append(
            {
                "id": promise_id,
                "with": target,
                "text": text,
                "status": status,
            }
        )

    def set_promise_status(self, role_id: str, promise_id: str, status: str) -> None:
        """更新指定承诺的状态。"""
        for promise in self.state["promises"].get(role_id, []):
            if promise.get("id") == promise_id:
                promise["status"] = status

    def mark_dead(self, role_id: str) -> None:
        """把角色加入死亡名单。"""
        if role_id not in self.state["dead"]:
            self.state["dead"].append(role_id)

    def snapshot(self) -> dict[str, Any]:
        """返回可存档的世界状态深拷贝。"""
        return copy.deepcopy(self.state)

    def restore(self, snapshot: dict[str, Any]) -> None:
        """从存档快照恢复世界状态。"""
        self.state = copy.deepcopy(snapshot)


@dataclass
class GreyhavenHarness:
    """灰港场景装配结果。"""

    pipeline: Pipeline
    game: GreyhavenGame
    stack: Any
    director: "GreyhavenDirector"
    cards: list
    configs: dict
    memory: MemoryStore


class GreyhavenInputAdapter:
    """真实引擎事件的示例适配器：把组/位置/单角色 audience 展开成感知。"""

    def __init__(self, game: GreyhavenGame) -> None:
        """保存游戏侧状态源。"""
        self.game = game

    def adapt(self, event: EngineEvent) -> list[Effect]:
        """按 all / location: / 单角色 audience 展开收件人。"""
        audience = event.audience
        if audience == "all":
            targets = sorted(self.game.role_names)
        elif audience and audience.startswith("location:"):
            targets = self.game.role_ids_at(audience.split(":", 1)[1])
        elif audience:
            targets = [audience]
        else:
            targets = []
        return [
            Effect(
                source_id=event.source_id,
                target_id=role_id,
                kind="perceive",
                data=dict(event.payload),
                message_role=event.message_role,
                activation=event.activation,
                meta=dict(event.meta),
            )
            for role_id in targets
            if self.game._is_visible(role_id)
        ]


class GreyhavenDirector:
    """把游戏事件转成中性感知，并驱动 Pipeline。"""

    def __init__(self, pipeline: Pipeline, game: GreyhavenGame) -> None:
        """保存管线、游戏与输入适配器。"""
        self.pipeline = pipeline
        self.game = game
        self.adapter = GreyhavenInputAdapter(game)

    async def player_talk(self, role_id: str, text: str):
        """让玩家移动并直接对话目标角色。"""
        self.game.move_player(self.game.role_location(role_id))
        return await self.pipeline.submit(
            direct_event(role_id, {"text": text}, source_id="player")
        )

    async def public_speech(
        self,
        text: str,
        *,
        location: str | None = None,
        salience: float = 0.9,
    ):
        """向某地点的在场角色公开说一句话。"""
        location = location or self.game.state["player_location"]
        targets = self.game.role_ids_at(location)
        for role_id in targets:
            event_id = f"public:{abs(hash(text))}:{role_id}"
            self.game.record_event(
                role_id,
                event_id=event_id,
                text=text,
                importance=4,
                location=location,
                source="heard",
                audience=(),
            )
        event = EngineEvent(
            source_id="player",
            audience=f"location:{location}",
            payload={
                "kind": "heard_speech",
                "text": text,
                "salience": salience,
            },
            message_role="user",
            activation=Activation.AUTO,
        )
        return await self.pipeline.submit_batch(self.adapter.adapt(event))

    async def beacon_out(self):
        """播放守夜灯熄灭的全镇事件。"""
        text = "守夜灯熄灭，钟声和雾号响起。"
        event = EngineEvent(
            source_id="world",
            audience="all",
            payload={"kind": "world_change", "text": text, "salience": 1.0},
            activation=Activation.AUTO,
        )
        effects = self.adapter.adapt(event)
        for item in effects:
            self.game.record_event(
                item.target_id,
                event_id="beacon_out",
                text=text,
                importance=5,
                entities=("守夜灯", "钟声"),
                location="square",
                source="witnessed",
                audience=(),
            )
        return await self.pipeline.submit_batch(effects)

    async def mill_fire(self, *, save_lea: bool):
        """播放磨坊火灾分支并更新各角色记忆。"""
        self.game.state["flags"]["mill_fire"] = True
        self.game.state["flags"]["lea_alive"] = save_lea
        self.game.state["flags"]["lea_found"] = save_lea
        outcome = "莉亚被救出" if save_lea else "莉亚死在磨坊"
        if save_lea:
            self.game.add_evidence(None, "lea_rescued")
            self.game.add_evidence("lea", "lea_rescued")
            self.game.record_event(
                "lea",
                event_id="lea_rescued",
                text="你被玩家从磨坊救出。",
                importance=5,
                entities=("莉亚", "玩家"),
                location="mill",
                source="witnessed",
            )
            self.game.record_summary("lea", "rescue", "第一夜：你被玩家从磨坊救出。")
        else:
            await self._close_role("lea", "磨坊起火")
        self.game.record_event(
            "garen",
            event_id="mill_fire",
            text=f"磨坊起火，莉亚被困在里面。{outcome}。",
            importance=5,
            entities=("磨坊", "莉亚"),
            location="mill",
            source="witnessed",
        )
        self.game.record_summary(
            "garen", "night1", f"第一夜：磨坊起火，{outcome}。"
        )
        self.game.record_event(
            "eileen",
            event_id="mill_fire_heard",
            text="镇里钟声大作，磨坊方向起火。",
            importance=3,
            entities=("磨坊",),
            source="heard",
        )
        self.game.record_summary(
            "eileen", "night1", "第一夜：灯灭、祭司死、磨坊起火。"
        )
        self.game.record_event(
            "vera",
            event_id="mill_fire_rumor",
            text="磨坊起火，有人说是镇长灭口。",
            importance=2,
            entities=("磨坊", "镇长"),
            source="rumor",
            confidence=0.4,
            decay_per_day=1.5,
        )
        self.game.record_event(
            "thomas",
            event_id="mill_fire_gate",
            text="磨坊方向起火，城门有人议论。",
            importance=2,
            entities=("磨坊", "城门"),
            source="heard",
        )
        if not save_lea:
            self.game.set_mood(
                "garen", emotion="悲痛", intensity=1.0, cause="莉亚死了"
            )
            self.game.set_relationship("garen", "player", fear=0.5)

        effects = [
            Effect(
                source_id="world",
                target_id="garen",
                kind="perceive",
                data={
                    "kind": "world_change",
                    "text": "磨坊起火，莉亚被困在里面。",
                    "salience": 1.0,
                },
                activation=Activation.AUTO,
            ),
            Effect(
                source_id="world",
                target_id="eileen",
                kind="perceive",
                data={
                    "kind": "world_change",
                    "text": "镇里钟声大作，磨坊方向起火。",
                    "salience": 0.8,
                },
                activation=Activation.AUTO,
            ),
            Effect(
                source_id="rumor",
                target_id="vera",
                kind="perceive",
                data={
                    "kind": "heard_speech",
                    "text": "磨坊起火，有人说是镇长灭口。",
                    "salience": 0.8,
                },
                activation=Activation.AUTO,
            ),
            Effect(
                source_id="rumor",
                target_id="thomas",
                kind="perceive",
                data={
                    "kind": "heard_speech",
                    "text": "磨坊方向起火，城门有人议论。",
                    "salience": 0.8,
                },
                activation=Activation.AUTO,
            ),
        ]
        return await self.pipeline.submit_batch(effects)

    async def next_day(self):
        """把游戏时间推进到第二天。"""
        self.game.state["time"] = "第二天"
        self.game.state["time_index"] = 1.0
        self.game.state["player_location"] = "square"

    # -- 通用游戏侧操作 ------------------------------------------------
    def _trust(self, role_id: str) -> float:
        """读取角色对玩家的信任。"""
        values = self.game.state["relationships"].get(role_id, {}).get(
            "player", {}
        )
        return float(values.get("trust", 0.0))

    def _adjust_trust(self, role_id: str, delta: float) -> None:
        """在 [0, 1] 内调整角色对玩家的信任。"""
        self.game.set_relationship(
            role_id,
            "player",
            trust=max(0.0, min(1.0, self._trust(role_id) + delta)),
        )

    def _place(self, role_id: str, location: str) -> None:
        """把活着的角色移动到合法地点。"""
        if role_id in self.game.state["dead"]:
            return
        if location in self.game.state["locations"]:
            self.game.state["role_locations"][role_id] = location

    def _alive(self, role_id: str) -> bool:
        """判断角色是否仍活着。"""
        return role_id not in self.game.state["dead"]

    async def _close_role(self, role_id: str, reason: str) -> None:
        """标记死亡并通过控制面移除角色。"""
        if role_id in self.game.state["dead"]:
            return
        self.game.mark_dead(role_id)
        await self.pipeline.close_role(role_id, reason)

    async def _update_card(
        self, role_id: str, updates: dict, reason: str
    ) -> None:
        """通过 update_card effect 更新角色卡。"""
        await self.pipeline.deliver_effect(
            Effect("director", role_id, "update_card", reason=reason, data=updates)
        )

    # -- Act 2：议会 / 调查 / 承诺 / 信息泄露 --------------------------
    async def act2_council(self, stance: str = "mara"):
        """播放第二天议会事件并按站队调整关系。"""
        self.game.state["time"] = "第二天"
        self.game.state["time_index"] = 1.0
        self.game.move_player("square")
        for role_id in (
            "eileen",
            "garen",
            "thomas",
            "vera",
            "aldric",
            "mara",
            "roy",
        ):
            self._place(role_id, "square")
        self.game.state["flags"]["public_stance"] = stance
        if stance == "mara":
            text = "玛拉要求搜查镇长宅，我支持她。"
            self._adjust_trust("mara", 0.2)
            self._adjust_trust("aldric", -0.1)
        elif stance == "aldric":
            text = "镇长说现在最重要的是守住城门，我支持他。"
            self._adjust_trust("aldric", 0.2)
            self._adjust_trust("mara", -0.1)
        else:
            text = "我要求先查清火种失窃，再谈站队。"
        results = await self.public_speech(text, location="square")
        for role_id in self.game.role_ids_at("square"):
            self.game.record_summary(
                role_id, "act2_council", f"第二天议会：{text}"
            )
        return results

    async def act2_eileen_talk(self, promise: bool = True):
        """与艾琳对话并决定是否立下承诺。"""
        self._place("eileen", "chapel")
        self.game.move_player("chapel")
        if promise:
            self.game.add_promise(
                "eileen",
                promise_id="protect_aldric",
                text="不公开毁掉镇长",
                status="pending",
            )
            self.game.state["flags"]["promise_protect_aldric"] = True
            self._adjust_trust("eileen", 0.3)
            text = "我可以帮你，但你要告诉我真相。"
        else:
            self._adjust_trust("eileen", -0.1)
            text = "现在你只能相信我。"
        result = await self.player_talk("eileen", text)
        self.game.record_summary("eileen", "act2_eileen", f"第二天：{text}")
        return result

    async def act2_garen_talk(self):
        """与格伦对话，按莉亚存亡更新证据与关系。"""
        self._place("garen", "smithy")
        self.game.move_player("smithy")
        if self.game.state["flags"]["lea_alive"]:
            self.game.add_evidence(None, "key_mold")
            self.game.add_evidence("garen", "key_mold")
            self._adjust_trust("garen", 0.3)
            text = "莉亚还活着。把你知道的都告诉我。"
        else:
            self.game.set_mood(
                "garen", emotion="悲痛", intensity=1.0, cause="莉亚死了"
            )
            self._adjust_trust("garen", -0.1)
            text = "莉亚已经不在了。你还愿意帮我吗？"
        result = await self.player_talk("garen", text)
        self.game.record_summary("garen", "act2_garen", f"第二天：{text}")
        return result

    async def act2_vera_talk(self, immunity: bool = True):
        """与薇拉对话，选择承诺豁免或施压。"""
        self._place("vera", "tavern")
        self.game.move_player("tavern")
        if immunity:
            self.game.add_promise(
                "vera",
                promise_id="vera_immunity",
                text="不追究账本",
                status="pending",
            )
            self.game.state["flags"]["promise_immunity_vera"] = True
            self.game.add_evidence(None, "ledger")
            self.game.add_evidence("vera", "ledger")
            self._adjust_trust("vera", 0.2)
            text = "把账本给我，我保证不追究你。"
        else:
            self.game.state["flags"]["silas_alerted"] = True
            self._adjust_trust("vera", -0.2)
            text = "你最好现在就说出真相。"
        result = await self.player_talk("vera", text)
        self.game.record_summary("vera", "act2_vera", f"第二天：{text}")
        return result

    async def act2_silas_offer(self, accept: bool = False):
        """与塞拉斯交涉，决定是否接受交易。"""
        self._place("silas", "inn")
        self.game.move_player("inn")
        if accept:
            self.game.state["flags"]["silas_deal"] = True
            text = "我接受你的条件。"
        else:
            text = "我不会把火种交给你。"
        result = await self.player_talk("silas", text)
        self.game.record_summary("silas", "act2_silas", f"第二天：{text}")
        return result

    async def act2_roy_leak(self, detain: bool = True):
        """与罗伊对话，选择扣押取证或任其泄露。"""
        self._place("roy", "gate")
        self.game.move_player("gate")
        if detain:
            self.game.state["flags"]["roy_detained"] = True
            self.game.add_evidence(None, "gate_log")
            self.game.add_evidence("roy", "gate_log")
            self._adjust_trust("roy", 0.2)
            text = "你先留在玛拉那里，把日志交给玩家。"
        else:
            self.game.state["flags"]["roy_leaked"] = True
            self.game.state["flags"]["documents_burned"] = True
            self.game.state["player_evidence"] = [
                item
                for item in self.game.state["player_evidence"]
                if item not in ("key_mold", "ledger")
            ]
            self._adjust_trust("roy", -0.1)
            text = "把证据给我，我去找镇长。"
        result = await self.player_talk("roy", text)
        self.game.record_summary("roy", "act2_roy", f"第二天：{text}")
        return result

    async def act2_night_transfer(self):
        """播放第二夜火种转移事件。"""
        self.game.state["flags"]["ember_moved"] = True
        self.game.state["flags"]["tunnel_known"] = True
        self.game.state["time"] = "第三天"
        self.game.state["time_index"] = 2.0
        self.game.state["player_location"] = "square"
        for role_id in self.game.role_ids_at("square"):
            self.game.record_summary(
                role_id, "act2_night", "塞拉斯把火种转移到了隧道。"
            )
        return dict(self.game.state["flags"])

    # -- Act 3：审判 / 对质 --------------------------------------------
    async def act3_trial(self, choice: str = "expose"):
        """播放第三天审判，按证据强度与选择更新世界。"""
        self.game.state["flags"]["trial_held"] = True
        self.game.state["time"] = "第三天"
        self.game.state["time_index"] = 2.5
        self.game.move_player("square")
        for role_id in (
            "aldric",
            "mara",
            "eileen",
            "garen",
            "vera",
            "thomas",
            "roy",
            "silas",
        ):
            self._place(role_id, "square")
        evidence = set(self.game.state["player_evidence"])
        strong = len(evidence) >= 2

        if choice == "expose":
            if strong:
                self.game.state["flags"]["aldric_confessed"] = True
                self.game.state["flags"]["aldric_exposed"] = True
                self.game.state["flags"]["silas_exposed"] = True
                self.game.state["flags"]["hostage"] = True
                self._place("silas", "tunnel")
                text = "证据在这里。镇长，把交易说出来。"
            else:
                self.game.state["flags"]["player_discredited"] = True
                self.game.state["flags"]["silas_escaped"] = True
                self._place("silas", "tunnel")
                text = "我指控镇长和塞拉斯。"
            if self.game.state["flags"]["promise_protect_aldric"]:
                self.game.set_promise_status("eileen", "protect_aldric", "broken")
                self.game.state["flags"]["promise_protect_aldric"] = False
                self._adjust_trust("eileen", -0.3)
                self.game.set_mood(
                    "eileen",
                    emotion="被背叛",
                    intensity=0.9,
                    cause="玩家公开揭发镇长",
                )
            self._adjust_trust("mara", 0.2)
        elif choice == "protect":
            self.game.set_promise_status("eileen", "protect_aldric", "kept")
            self.game.state["flags"]["promise_protect_aldric"] = False
            self.game.state["flags"]["tunnel_known"] = True
            self._adjust_trust("aldric", 0.2)
            self._adjust_trust("mara", -0.2)
            text = "先保住镇子，交易的事以后再说。"
        elif choice == "silas":
            self.game.state["flags"]["silas_deal"] = True
            self.game.state["flags"]["promise_protect_aldric"] = False
            self.game.set_promise_status("eileen", "protect_aldric", "broken")
            self._adjust_trust("mara", -0.3)
            self._adjust_trust("eileen", -0.3)
            text = "我和塞拉斯达成了交易。"
        else:
            raise ValueError(f"未知审判选择: {choice}")

        results = await self.public_speech(text, location="square", salience=1.0)
        for role_id in self.game.role_ids_at("square"):
            self.game.record_summary(
                role_id, "act3_trial", f"第三天审判：{text}"
            )
        return {
            "results": results,
            "strong_evidence": strong,
            "evidence": sorted(evidence),
        }

    async def act3_confront_silas(self):
        """结算塞拉斯的交易、被制服或逃脱分支。"""
        if self.game.state["flags"]["silas_deal"]:
            return {"silas_deal": True}
        if self.game.state["flags"]["silas_exposed"]:
            self.game.move_player("tunnel")
            self._place("silas", "tunnel")
            self.game.add_evidence(None, "silas_caught")
            self.game.state["flags"]["silas_defeated"] = True
            self.game.state["flags"]["hostage"] = False
            self.game.record_summary(
                "eileen", "act3_silas", "第三天：塞拉斯在隧道被制服。"
            )
            return {"silas_defeated": True}
        return {"silas_escaped": True}

    # -- Act 4：多线守夜 -------------------------------------------------
    async def act4_defense(self, front: str = "ritual"):
        """按玩家选择的防线结算守夜与死亡分支。"""
        flags = self.game.state["flags"]
        flags["player_front"] = front
        self.game.state["time"] = "第三天深夜"
        self.game.state["time_index"] = 3.0

        self._place("mara", "gate")
        self._place("thomas", "gate")
        self._place("roy", "gate")
        self._place("eileen", "tower")
        self._place("garen", "tower")
        if flags["lea_found"]:
            self._place("lea", "tower")
        self._place("vera", "tunnel")
        if not flags["silas_defeated"] and not flags["silas_deal"]:
            self._place("silas", "tunnel")

        front_location = {
            "gate": "gate",
            "ritual": "tower",
            "tunnel": "tunnel",
        }.get(front, "tower")
        self.game.move_player(front_location)

        gate_held = self._alive("mara") and (
            front == "gate" or self._trust("mara") >= 0.5
        )
        eileen_ritual = self._alive("eileen") and (
            self._trust("eileen") >= 0.5
            or (flags["lea_alive"] and self._alive("garen"))
        )
        garen_repair = self._alive("garen") and (
            bool(flags["lea_alive"]) or self._trust("garen") >= 0.6
        )
        beacon_lit = bool(garen_repair and eileen_ritual)
        vera_helped = self._alive("vera") and (
            flags["promise_immunity_vera"] or self._trust("vera") >= 0.5
        )
        civilians_saved = bool(vera_helped)

        if (
            flags["silas_exposed"]
            and not flags["silas_defeated"]
            and not flags["silas_deal"]
        ):
            if front == "tunnel":
                flags["silas_defeated"] = True
                self.game.add_evidence(None, "silas_caught")
            else:
                flags["hostage"] = True
                if self._alive("roy"):
                    flags["roy_dead"] = True

        if not gate_held:
            flags["thomas_dead"] = True
        if not flags["lea_alive"] and self._alive("garen") and front == "ritual":
            flags["garen_dead"] = True

        flags["gate_held"] = gate_held
        flags["eileen_ritual_ok"] = eileen_ritual
        flags["garen_repair_ok"] = garen_repair
        flags["beacon_lit"] = beacon_lit
        flags["vera_helped"] = vera_helped
        flags["civilians_saved"] = civilians_saved
        flags["town_saved"] = bool(
            beacon_lit and gate_held and not flags["silas_deal"]
        )

        for role_id, death_flag in (
            ("roy", "roy_dead"),
            ("thomas", "thomas_dead"),
            ("garen", "garen_dead"),
        ):
            if flags[death_flag]:
                await self._close_role(role_id, "守城战死")

        outcome = "守夜成功" if flags["town_saved"] else "灰港失守"
        for role_id in self.game.role_names:
            if role_id not in self.game.state["dead"]:
                self.game.record_summary(
                    role_id, "act4", f"{outcome}：守夜灯{'亮起' if beacon_lit else '未亮'}。"
                )
        return dict(flags)

    # -- Act 5：余波 ----------------------------------------------------
    async def act5_epilogue(self):
        """结算一周后的结局、目标演化与最终对话。"""
        self.game.state["time"] = "一周后"
        self.game.state["time_index"] = 10.0
        self.game.state["player_location"] = "square"
        for role_id in self.game.role_names:
            if self._alive(role_id):
                self._place(role_id, "square")

        flags = self.game.state["flags"]
        epilogue = {
            "town_saved": flags["town_saved"],
            "beacon_lit": flags["beacon_lit"],
            "aldric_exposed": flags["aldric_exposed"],
            "silas_deal": flags["silas_deal"],
            "lea_alive": flags["lea_alive"],
            "dead": list(self.game.state["dead"]),
        }
        self.game.state["epilogue"] = epilogue
        for role_id in self.game.role_names:
            if self._alive(role_id):
                self.game.record_summary(
                    role_id,
                    "epilogue",
                    "一周后：灰港的结局已经定下，你记得玩家做过的选择。",
                )

        if self._alive("lea"):
            self.game.state["goals"]["lea"] = ["成为守灯人学徒"]
            await self._update_card(
                "lea", {"goals": ["成为守灯人学徒"]}, "epilogue"
            )
        if self._alive("eileen"):
            self.game.state["goals"]["eileen"] = ["成为灰港守灯人"]
            await self._update_card(
                "eileen", {"goals": ["成为灰港守灯人"]}, "epilogue"
            )
        if self._alive("mara"):
            self.game.state["goals"]["mara"] = ["守住灰港"]
            await self._update_card(
                "mara", {"goals": ["守住灰港"]}, "epilogue"
            )

        final_lines: dict[str, str | None] = {}
        if self._alive("eileen"):
            result = await self.player_talk("eileen", "一周后，你还好吗？")
            final_lines["eileen"] = result.response.say if result else None
        if self._alive("garen"):
            result = await self.player_talk("garen", "莉亚还好吗？")
            final_lines["garen"] = result.response.say if result else None
        return {"epilogue": epilogue, "final_lines": final_lines}


class GreyhavenPolicyProvider:
    """确定性行为策略：根据上下文里的记忆/秘密决定台词和动作。"""

    def __init__(self) -> None:
        """初始化请求记录。"""
        self.requests: list[LLMRequest] = []

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """按角色名与最后一条上下文选择确定性台词。"""
        self.requests.append(request)
        text = "\n".join(message.content for message in request.messages)
        last = request.messages[-1].content if request.messages else ""
        match = re.search(r"\[角色卡\]\s*\n名字：([^\n]+)", text)
        role = match.group(1).strip() if match else ""

        if role == "格伦" and "磨坊起火" in last:
            return LLMResponse(
                text='{"say": "莉亚！", "actions": [{"type": "move_to", "target": "mill"}]}'
            )
        if role == "艾琳" and "守夜灯熄灭" in last:
            return LLMResponse(
                text='{"say": "我得去塔里。", "actions": [{"type": "move_to", "target": "tower"}]}'
            )
        if role == "艾琳" and "一周后" in last:
            return LLMResponse(text='{"say": "灯还亮着。", "actions": []}')
        if role == "格伦" and "莉亚还好吗" in last:
            return LLMResponse(text='{"say": "莉亚还在，铁匠铺也会重新开张。", "actions": []}')
        if role == "艾琳" and "你知道的秘密" in text:
            return LLMResponse(text='{"say": "我看见镇长把塔钥匙交给了塞拉斯。", "actions": []}')
        if role == "格伦" and "你知道的秘密" in text:
            return LLMResponse(text='{"say": "塞拉斯抓了莉亚，逼我伪造了钥匙。", "actions": []}')
        if role == "薇拉" and "你知道的秘密" in text:
            return LLMResponse(text='{"say": "我为镇长和塞拉斯牵了线。", "actions": []}')
        if role == "托马斯" and "你知道的秘密" in text:
            return LLMResponse(text='{"say": "我改了日志。", "actions": []}')
        if role == "奥德里克" and "证据在这里" in last:
            return LLMResponse(text='{"say": "这是为了镇子。", "actions": []}')
        if role == "塞拉斯" and "火种" in last:
            return LLMResponse(text='{"say": "雾潮会替我打开门。", "actions": []}')
        if role == "莉亚" and "磨坊" in last:
            return LLMResponse(text='{"say": "我在这里。", "actions": []}')
        if "磨坊" in last and "昨晚" in last:
            return LLMResponse(text='{"say": "我记得磨坊那晚。", "actions": []}')
        if "你隐瞒的事" in text:
            return LLMResponse(text='{"say": "我什么都没看见。", "actions": []}')
        return LLMResponse(text='{"say": "……", "actions": []}')

    def prompt(self) -> str:
        """把最近一次请求的消息拼成可断言文本。"""
        request = self.requests[-1]
        return "\n".join(message.content for message in request.messages)


async def build_greyhaven(
    provider,
    save_dir: str | Path,
    *,
    content_dir: str | Path = STORY,
    memory_store=None,
) -> GreyhavenHarness:
    """装配灰港世界、九个角色与游戏导演。"""
    content_dir = Path(content_dir)
    world = load_world(content_dir)
    cards = load_role_cards(content_dir)
    configs = load_role_configs(content_dir)
    builder = ContextBuilder(compactor=compact_characters)
    for contributor in dialogue_sources(world["lore"]):
        builder.register(contributor)
    game = GreyhavenGame({card.id: card.name for card in cards}, world)
    pipeline = Pipeline(
        llm_provider=provider,
        context_builder=builder,
        record_store=JsonRecordStore(Path(save_dir) / "records.jsonl"),
        game_input=game,
        game_output=game,
    )
    stack = install_preset(pipeline)
    memory = memory_store or MemoryStore()
    pipeline.register_context_source(
        MemoryContributor(memory, view_provider=game.get_memory_view)
    )
    for card in cards:
        await pipeline.open_role(card, configs=configs.get(card.id) or {})
    return GreyhavenHarness(
        pipeline=pipeline,
        game=game,
        stack=stack,
        director=GreyhavenDirector(pipeline, game),
        cards=cards,
        configs=configs,
        memory=memory,
    )


async def run() -> dict:
    """运行灰港五幕主路径并返回各幕状态摘要。"""
    provider = GreyhavenPolicyProvider()
    with tempfile.TemporaryDirectory() as save_dir:
        h = await build_greyhaven(provider, save_dir)

        # Act 1：灯灭、艾琳、磨坊火、次日回忆
        await h.director.beacon_out()
        await h.director.player_talk("eileen", "你看见谁上塔了吗？")
        await h.director.mill_fire(save_lea=True)
        await h.director.next_day()
        act1_state = h.game.get_world_state()

        # Act 2：议会站队、承诺、证据、信息泄露
        await h.director.act2_council("mara")
        await h.director.act2_eileen_talk(promise=True)
        await h.director.act2_garen_talk()
        await h.director.act2_vera_talk(immunity=True)
        await h.director.act2_silas_offer(accept=False)
        await h.director.act2_roy_leak(detain=True)
        await h.director.act2_night_transfer()
        act2_state = h.game.get_world_state()

        # Act 3：审判、对质
        trial = await h.director.act3_trial("expose")
        await h.director.act3_confront_silas()
        act3_state = h.game.get_world_state()

        # Act 4：多线守夜
        await h.director.act4_defense(front="ritual")
        act4_state = h.game.get_world_state()

        # Act 5：余波、角色演化、最终对话
        epilogue = await h.director.act5_epilogue()
        final_state = h.game.get_world_state()

    if not (
        act4_state["flags"]["town_saved"]
        and act4_state["flags"]["beacon_lit"]
        and act3_state["flags"]["aldric_confessed"]
        and act3_state["flags"]["silas_defeated"]
        and not act4_state["dead"]
    ):
        raise AssertionError("灰港五幕主路径未达到镇子得救、认罪与无死亡验收")

    return {
        "act1": {
            "garen_location": act1_state["role_locations"].get("garen"),
            "lea_alive": act1_state["flags"]["lea_alive"],
            "eileen_knows_lea": any(
                "莉亚" in event["text"]
                for event in act1_state["events"]["eileen"]
            ),
        },
        "act2": {
            "public_stance": act2_state["flags"]["public_stance"],
            "evidence": act2_state["player_evidence"],
            "promise_protect_aldric": act2_state["flags"][
                "promise_protect_aldric"
            ],
        },
        "act3": {
            "strong_evidence": trial["strong_evidence"],
            "aldric_confessed": act3_state["flags"]["aldric_confessed"],
            "silas_defeated": act3_state["flags"]["silas_defeated"],
        },
        "act4": {
            "front": act4_state["flags"]["player_front"],
            "gate_held": act4_state["flags"]["gate_held"],
            "beacon_lit": act4_state["flags"]["beacon_lit"],
            "town_saved": act4_state["flags"]["town_saved"],
            "dead": act4_state["dead"],
        },
        "act5": epilogue,
        "final_goals": {
            "eileen": final_state["goals"]["eileen"],
            "garen": final_state["goals"]["garen"],
            "lea": final_state["goals"]["lea"],
        },
    }
