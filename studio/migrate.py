"""旧版项目形状到当前 schema 的单向迁移。

迁移只处理项目 JSON 形状，不进入运行期 schema：`story` 列表转换为单链
`story_tree`；旧版平铺 `beats` 按“每个节拍一个回合”转换为 `rounds`，保留
原先逐拍推进的节奏。迁移完成并保存后，项目只按新 schema 加载，不存在
双形状读取。
"""

from __future__ import annotations

import copy
from typing import Any


def migrate_project_data(raw: dict[str, Any]) -> dict[str, Any]:
    """把旧故事线与旧节拍形状转换为当前项目字典。"""
    if not isinstance(raw, dict):
        raise ValueError("项目 JSON 必须是对象")
    data = copy.deepcopy(raw)
    if "story" in data:
        if "story_tree" in data:
            raise ValueError(
                "项目同时包含 story 与 story_tree，无法判断迁移目标"
            )
        _migrate_story(data)
    elif "story_tree" not in data:
        raise ValueError("项目既没有 story 也没有 story_tree")
    _migrate_scenes(data)
    return data


def _migrate_story(data: dict[str, Any]) -> None:
    """把旧 `story` 列表就地转换为 `story_tree`。"""
    items = data.pop("story")
    if not isinstance(items, list):
        raise ValueError("project.story 必须是数组")
    scenes = data.setdefault("scenes", [])
    if not isinstance(scenes, list):
        raise ValueError("project.scenes 必须是数组")
    events = {
        item.get("id"): item
        for item in data.get("events", [])
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }
    scene_ids = {
        item.get("id")
        for item in scenes
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }
    event_scene_ids: dict[str, str] = {}
    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    previous = ""
    for index, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"story[{index}] 必须是对象")
        kind = item.get("kind")
        ref = item.get("ref")
        if kind not in {"scene", "event"}:
            raise ValueError(f"story[{index}].kind 未知: {kind!r}")
        if not isinstance(ref, str) or not ref:
            raise ValueError(f"story[{index}].ref 不能为空")
        note = item.get("note", "")
        if not isinstance(note, str):
            raise ValueError(f"story[{index}].note 必须是字符串")
        if kind == "event":
            scene_id = event_scene_ids.get(ref)
            if scene_id is None:
                event = events.get(ref)
                if event is None:
                    raise ValueError(
                        f"story[{index}].ref 引用了未知事件: {ref}"
                    )
                scene_id = _unique_scene_id(f"{ref}_beat", scene_ids)
                scene_ids.add(scene_id)
                event_scene_ids[ref] = scene_id
                scenes.append(_event_scene(scene_id, ref, event))
        else:
            scene_id = ref
        node_id = f"story-{index}"
        nodes.append({"id": node_id, "scene_id": scene_id, "note": note})
        if previous:
            edges.append(
                {
                    "id": f"edge-{index - 1}",
                    "source": previous,
                    "target": node_id,
                    "label": "继续",
                    "data": {},
                }
            )
        previous = node_id
    data["story_tree"] = {
        "root_id": nodes[0]["id"] if nodes else "",
        "nodes": nodes,
        "edges": edges,
    }


def _migrate_scenes(data: dict[str, Any]) -> None:
    """把旧版平铺节拍就地转换为回合，并补齐结束条件字段。"""
    scenes = data.get("scenes", [])
    if not isinstance(scenes, list):
        raise ValueError("project.scenes 必须是数组")
    for index, scene in enumerate(scenes, start=1):
        if not isinstance(scene, dict):
            raise ValueError(f"scenes[{index}] 必须是对象")
        has_beats = "beats" in scene
        has_rounds = "rounds" in scene
        if has_beats and has_rounds:
            raise ValueError(
                f"scene {scene.get('id', index)} 同时包含 beats 与 rounds，"
                "无法判断迁移目标"
            )
        if has_beats:
            beats = scene.pop("beats")
            if not isinstance(beats, list):
                raise ValueError(
                    f"scene {scene.get('id', index)}.beats 必须是数组"
                )
            scene["rounds"] = [
                {"label": "", "beats": [beat]} for beat in beats
            ]
        elif not has_rounds:
            scene["rounds"] = []
        scene.setdefault("end_when", [])


def _event_scene(
    scene_id: str, event_id: str, event: dict[str, Any]
) -> dict[str, Any]:
    """为事件型故事条目生成单节拍场景。"""
    name = event.get("name")
    audience = event.get("audience")
    scene_name = name if isinstance(name, str) and name else event_id
    description = (
        f"由环境事件「{name}」迁移而来的单节拍场景。"
        if isinstance(name, str) and name
        else "由环境事件迁移而来的单节拍场景。"
    )
    return {
        "id": scene_id,
        "name": scene_name,
        "description": description,
        "participants": (
            [item for item in audience if isinstance(item, str)]
            if isinstance(audience, list)
            else []
        ),
        "rounds": [
            {
                "label": "",
                "beats": [
                    {"verb": "environment", "event_id": event_id, "note": ""}
                ],
            }
        ],
        "end_when": [],
        "reveals": [],
    }


def _unique_scene_id(base: str, used: set[str]) -> str:
    """生成不与现有场景冲突的迁移场景 id。"""
    candidate = base
    index = 2
    while candidate in used:
        candidate = f"{base}_{index}"
        index += 1
    return candidate
