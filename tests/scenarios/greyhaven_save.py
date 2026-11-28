"""灰港组合存档示例：游戏状态 + 角色历史/卡更新 + MemoryStore 一起存取。

这是集成层示例，不要求框架内置组合存档：
- game.snapshot() 保存世界真相、位置、关系、秘密、证据、分支；
- 每个活角色的 history / card 单独保存；
- memory_store.to_dict() 保存长期记忆、摘要、事件、关系渲染状态；
- 读取时先恢复角色历史/记忆，再恢复游戏状态和卡更新。
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

from conversation.role.store.memory import MemoryStore
from conversation.role.store.json_store import JsonRoleStore
from conversation.role.types import HistoryEntry
from conversation.types import Effect

from .greyhaven_chain import (
    GreyhavenHarness,
    GreyhavenPolicyProvider,
    build_greyhaven,
)

SAVE_VERSION = 4
CARD_FIELDS = (
    "name",
    "data",
    "persona",
    "fallback_lines",
    "goals",
    "secrets",
    "context_config",
    "tool_config",
    "plugin_config",
)


def _payload(card: Any, history) -> dict[str, Any]:
    """把一张角色卡与历史序列化成存档片段。"""
    return {
        "history": [
            {
                "kind": entry.kind,
                "payload": entry.payload,
                "source_id": entry.source_id,
                "meta": dict(entry.meta),
                "seq": entry.seq,
            }
            for entry in history
        ],
        "card": {field: getattr(card, field) for field in CARD_FIELDS},
    }


def _role_payload(view: Any, history) -> dict[str, Any]:
    """从只读视图与历史构造角色存档片段。"""
    return _payload(view.card, history)


def save_combined(harness: GreyhavenHarness, path: str | Path) -> None:
    """保存游戏状态、角色历史/卡与 MemoryStore 的组合存档。"""
    cards = {card.id: card for card in harness.cards}
    roles = {}
    for role_id in harness.game.role_names:
        view = harness.pipeline.get_role_view(role_id)
        if view is not None:
            roles[role_id] = _role_payload(
                view, harness.pipeline.get_role_history(role_id)
            )
        else:
            record = harness.pipeline.get_saved_role(role_id)
            roles[role_id] = _payload(cards[role_id], record.history)
    data = {
        "version": SAVE_VERSION,
        "game": harness.game.snapshot(),
        "memory": harness.stack.memory.to_dict(),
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
    store = JsonRoleStore(Path(save_dir))
    for role_id, record in data.get("roles", {}).items():
        store.save(
            role_id,
            [
                HistoryEntry(
                    item["kind"],
                    dict(item.get("payload") or {}),
                    source_id=item.get("source_id"),
                    meta=dict(item.get("meta") or {}),
                    seq=int(item.get("seq", 0)),
                )
                for item in record.get("history", [])
            ],
        )

    memory = MemoryStore.from_dict(data.get("memory", {}))
    harness = await build_greyhaven(provider, save_dir, memory_store=memory)
    harness.game.restore(data.get("game", {}))

    for role_id, record in data.get("roles", {}).items():
        card = record.get("card")
        if card and harness.pipeline.get_role_view(role_id) is not None:
            await harness.pipeline.deliver_effect(
                Effect(
                    "save",
                    role_id,
                    "update_card",
                    reason="restore_combined",
                    data=card,
                )
            )
    for role_id in harness.game.get_world_state().get("dead", []):
        if harness.pipeline.get_role_view(role_id) is not None:
            await harness.pipeline.close_role(role_id, "restored_dead")
    return harness


async def run() -> dict:
    """运行灰港组合存档的保存与恢复示例。"""
    provider = GreyhavenPolicyProvider()
    with tempfile.TemporaryDirectory() as save_dir:
        harness = await build_greyhaven(provider, save_dir)
        await harness.director.beacon_out()
        await harness.director.player_talk("eileen", "你看见谁上塔了吗？")
        await harness.director.mill_fire(save_lea=True)
        await harness.director.next_day()
        await harness.director.act2_council("mara")
        await harness.director.act2_eileen_talk(promise=True)
        await harness.director.act2_night_transfer()

    with tempfile.TemporaryDirectory() as directory:
        save_path = Path(directory) / "greyhaven_save.json"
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
            memory_count = len(loaded.stack.memory.for_role("eileen"))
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
        raise AssertionError("灰港组合存档未恢复世界、历史、记忆与后续对话")

    return {
        "game_time": state["time"],
        "lea_alive": state["flags"]["lea_alive"],
        "eileen_history_restored": "你看见谁上塔了吗？" in history_text,
        "eileen_memory_restored": memory_count > 0,
        "eileen_said": result.response.say if result else None,
        "note": "游戏状态 + 角色历史 + MemoryStore 组合存档往返；未调用真实模型",
    }
