"""灰港组合存档示例：游戏状态 + 角色历史/卡更新 + Lorebook 记忆一起存取。

这是集成层示例，不要求框架内置组合存档：
- game.snapshot() 保存世界真相、位置、关系、秘密、证据、分支；
- 每个角色的 card / configs 与记录流一起保存；
- memory_store.to_dict() 保存长期记忆、摘要、事件、关系渲染状态；
- 读取时先恢复角色历史/记忆，再恢复游戏状态和角色直属字段。
"""

from __future__ import annotations

import copy
import json
import tempfile
from pathlib import Path
from typing import Any

from examples.lorebook import MemoryStore
from conversation.role.store.record_store import JsonRecordStore
from conversation.role.types import RolePatch, RoleUpdate

from .greyhaven_chain import (
    GreyhavenHarness,
    GreyhavenPolicyProvider,
    build_greyhaven,
)

CARD_FIELDS = (
    "name",
    "data",
    "persona",
    "fallback_lines",
    "goals",
    "secrets",
)


def _payload(card: Any, configs: dict[str, Any], records) -> dict[str, Any]:
    """把一张角色卡、开放配置与权威记录序列化成存档片段。"""
    return {
        "records": [
            {"kind": record.kind, "data": copy.deepcopy(record.data)}
            for record in records
        ],
        "card": {field: getattr(card, field) for field in CARD_FIELDS},
        "configs": copy.deepcopy(configs),
    }


def _role_payload(view: Any, records) -> dict[str, Any]:
    """从只读视图与权威记录构造角色存档片段。"""
    return _payload(view.card, view.configs, records)


def save_combined(harness: GreyhavenHarness, path: str | Path) -> None:
    """保存游戏状态、角色历史/卡与 MemoryStore 的组合存档。"""
    cards = {card.id: card for card in harness.cards}
    roles = {}
    for role_id in harness.game.role_names:
        view = harness.pipeline.get_role_view(role_id)
        if view is not None:
            roles[role_id] = _role_payload(
                view, harness.pipeline.get_role_records(role_id)
            )
        else:
            roles[role_id] = _payload(
                cards[role_id],
                harness.configs.get(role_id) or {},
                harness.pipeline.get_role_records(role_id),
            )
    data = {
        "game": harness.game.snapshot(),
        "memory": harness.memory.to_dict(),
        "roles": roles,
    }
    Path(path).write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )


async def load_combined(
    path: str | Path,
    save_dir: str | Path,
    provider,
) -> GreyhavenHarness:
    """恢复组合存档并返回重新装配的灰港 harness。"""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    store = JsonRecordStore(Path(save_dir) / "records.jsonl")
    store.clear()
    for role_id, record in data.get("roles", {}).items():
        for item in record.get("records", []):
            payload = dict(item.get("data") or {})
            payload["role_id"] = role_id
            store.append(str(item["kind"]), payload)

    memory = MemoryStore.from_dict(data.get("memory", {}))
    harness = await build_greyhaven(provider, save_dir, memory_store=memory)
    harness.game.restore(data.get("game", {}))

    for role_id, record in data.get("roles", {}).items():
        card = record.get("card")
        if card and harness.pipeline.get_role_view(role_id) is not None:
            updates = [RoleUpdate("card", card)]
            configs = record.get("configs")
            if configs is not None:
                updates.append(RoleUpdate("configs", configs))
            harness.pipeline.roles.apply(
                role_id, RolePatch(updates=tuple(updates))
            )
    for role_id in harness.game.get_world_state().get("dead", []):
        if harness.pipeline.get_role_view(role_id) is not None:
            await harness.pipeline.close_role(role_id, "restored_dead")
    return harness


async def seed_save_path(harness: GreyhavenHarness) -> None:
    """推进到组合存档用例共享的第二幕结尾。"""
    await harness.director.beacon_out()
    await harness.director.player_talk("eileen", "你看见谁上塔了吗？")
    await harness.director.mill_fire(save_lea=True)
    await harness.director.next_day()
    await harness.director.act2_council("mara")
    await harness.director.act2_eileen_talk(promise=True)
    await harness.director.act2_night_transfer()


async def run() -> dict:
    """运行灰港组合存档的保存与恢复示例。"""
    provider = GreyhavenPolicyProvider()
    with tempfile.TemporaryDirectory() as directory:
        save_path = Path(directory) / "greyhaven_save.json"
        with tempfile.TemporaryDirectory() as save_dir:
            harness = await build_greyhaven(provider, save_dir)
            await seed_save_path(harness)
            save_combined(harness, save_path)

        loaded_provider = GreyhavenPolicyProvider()
        with tempfile.TemporaryDirectory() as restored_dir:
            loaded = await load_combined(
                save_path, restored_dir, loaded_provider
            )
            result = await loaded.director.player_talk(
                "eileen", "你还记得第一夜吗？"
            )
            state = loaded.game.get_world_state()
            memory_count = len(loaded.memory.for_role("eileen"))
            history_text = "\n".join(
                json.dumps(entry.payload, ensure_ascii=False, sort_keys=True)
                for entry in loaded.pipeline.get_role_history("eileen")
            )

    if not (
        state["flags"]["lea_alive"]
        and "你看见谁上塔了吗？" in history_text
        and memory_count > 0
        and result is not None
        and result.response.say
    ):
        raise AssertionError(
            "灰港组合存档未恢复世界、历史、记忆与后续对话: "
            f"lea_alive={state['flags']['lea_alive']}, "
            f"history={'你看见谁上塔了吗？' in history_text}, "
            f"memory={memory_count}, result={result!r}"
        )

    return {
        "game_time": state["time"],
        "lea_alive": state["flags"]["lea_alive"],
        "eileen_history_restored": "你看见谁上塔了吗？" in history_text,
        "eileen_memory_restored": memory_count > 0,
        "eileen_said": result.response.say if result else None,
        "note": "游戏状态 + 角色历史 + MemoryStore 组合存档往返；未调用真实模型",
    }
