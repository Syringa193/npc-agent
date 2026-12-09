"""Studio 内置项目模板，供 CLI 初始化与快速试玩。"""

from __future__ import annotations

from typing import Any


def make_template(name: str) -> dict[str, Any]:
    """返回可编辑的游戏或互动叙事项目模板。"""
    if name == "game":
        return _game_template()
    if name == "narrative":
        return _narrative_template()
    raise ValueError(f"未知模板: {name}")


def _game_template() -> dict[str, Any]:
    """构造多角色反应式游戏模板。"""
    return {
        "name": "石炉村工作室",
        "mode": "game",
        "profile": "reactive",
        "description": "两个角色、一条通道和一个可触发场景的最小游戏项目。",
        "provider": {"kind": "mock", "model": "mock"},
        "lore": "石炉村依山而建，钟声会在黄昏响起。",
        "state": {"time_of_day": "黄昏", "day": 1},
        "role_views": {
            "blacksmith": {"my_location": "铁匠铺", "time_of_day": "黄昏"},
            "elder": {"my_location": "广场", "time_of_day": "黄昏"},
        },
        "roles": [
            {
                "id": "blacksmith",
                "name": "铁匠罗恩",
                "persona": "直率、务实，擅长修理器械，对陌生人的故事保持谨慎。",
                "goals": ["修好村口的旧风车"],
                "context": {"history_window": 20},
                "plugin_config": {
                    "activation": {"threshold": 0.35, "cooldown_seconds": 0}
                },
            },
            {
                "id": "elder",
                "name": "村长艾琳",
                "persona": "温和但敏锐，了解村中旧事，不喜欢轻易许诺。",
                "goals": ["查明钟声异常的原因"],
                "context": {"history_window": 20},
                "plugin_config": {
                    "activation": {"threshold": 0.25, "cooldown_seconds": 0}
                },
            },
        ],
        "channels": [
            {"source": "blacksmith", "target": "elder", "can_activate": True},
            {"source": "elder", "target": "blacksmith", "can_activate": True},
        ],
        "facts": [
            {
                "id": "broken_axle",
                "text": "风车的主轴在昨晚已经断裂，不是普通磨损。",
                "known_by": ["blacksmith"],
                "reveal_to": ["elder"],
                "tags": ["windmill", "evidence"],
            }
        ],
        "scenes": [
            {
                "id": "market",
                "name": "黄昏集市",
                "description": "罗恩在集市碰到艾琳，决定说出风车断轴的发现。",
                "participants": ["blacksmith", "elder"],
                "event": {"kind": "scene", "salience": 0.8, "max_depth": 0},
                "reveals": ["broken_axle"],
            }
        ],
        "script": [
            {"verb": "ask", "target": "blacksmith", "text": "你好，听说风车停了？", "max_depth": 0},
            {"verb": "announce", "target": "all", "text": "钟声响了，你们听见了吗？"},
        ],
    }


def _narrative_template() -> dict[str, Any]:
    """构造纯说话、逐步揭示信息的互动叙事模板。"""
    return {
        "name": "雾港来信",
        "mode": "narrative",
        "profile": "speech",
        "description": "两章互动短篇：玩家逐步获得信息，角色只通过说话回应。",
        "provider": {
            "kind": "scripted",
            "responses": [
                "你终于来了。我一直担心那封信根本到不了你手上。",
                "信里说，灯塔不是被风吹灭的。有人先切断了底层的线路。",
                "那我们今晚就去灯塔。你带路，我带上工具箱。",
                "好。但在出发前，你要答应我：看到任何异常，都先告诉我。",
            ],
        },
        "lore": "雾港的灯塔已经三十年没有熄灭，今晚却突然陷入黑暗。",
        "state": {"chapter": 1, "trust": 0.4},
        "role_views": {
            "lin": {"location": "旧车站", "chapter": 1},
            "zhou": {"location": "维修铺", "chapter": 1},
        },
        "roles": [
            {
                "id": "lin",
                "name": "林夏",
                "persona": "记者，观察敏锐，说话直接，对未经验实的消息保持怀疑。",
                "goals": ["查清灯塔熄灭的真相"],
                "context": {"history_window": 30},
            },
            {
                "id": "zhou",
                "name": "周叔",
                "persona": "灯塔维修员，沉稳克制，熟悉港口的每一条旧线路。",
                "goals": ["在风暴来临前恢复灯塔"],
                "context": {"history_window": 30},
            },
        ],
        "channels": [],
        "facts": [
            {
                "id": "cut_wire",
                "text": "灯塔底层的主线路被人为切断，切口很新。",
                "known_by": ["zhou"],
                "reveal_to": ["lin"],
                "tags": ["lighthouse", "truth"],
            }
        ],
        "scenes": [
            {
                "id": "chapter1",
                "name": "第一章：没有灯的站台",
                "description": "林夏在旧车站读到一封没有署名的信。",
                "participants": ["lin"],
                "event": {"kind": "chapter", "chapter": 1, "max_depth": 0},
                "reveals": [],
            },
            {
                "id": "chapter2",
                "name": "第二章：断开的线路",
                "description": "周叔说出断线真相，林夏决定与他连夜前往灯塔。",
                "participants": ["lin", "zhou"],
                "event": {"kind": "chapter", "chapter": 2, "max_depth": 0},
                "reveals": ["cut_wire"],
            },
        ],
        "script": [
            {"verb": "ask", "target": "lin", "text": "这封信是谁寄来的？", "max_depth": 0},
            {
                "verb": "ask",
                "target": "zhou",
                "text": "周叔，灯塔到底发生了什么？",
                "reveals": ["cut_wire"],
                "max_depth": 0,
            },
        ],
    }


def template_names() -> tuple[str, ...]:
    """返回可用模板名称。"""
    return ("game", "narrative")


__all__ = ["make_template", "template_names"]
