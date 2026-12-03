"""内容资产加载：世界设定与角色卡是 JSON 数据，不是代码。

卡片 influence → 通道权限的提取是资产约定，供 demo 与场景装配使用；框架只
接收显式 ChannelPlan/权限表，不解释资产字段。
"""

import json
from pathlib import Path
from typing import Any

from conversation.role.types import RoleCard
from pipeline.channels import ChannelPlan


def load_world(content_dir: Path) -> dict[str, Any]:
    """读取 world.json: {"lore": "...", "initial_state": {...}}。"""
    return json.loads((Path(content_dir) / "world.json").read_text(encoding="utf-8"))


def _role_files(content_dir: Path) -> list[dict[str, Any]]:
    """读取并按文件名排序角色原始 JSON。"""
    return [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted((Path(content_dir) / "roles").glob("*.json"))
    ]


def load_role_cards(content_dir: Path) -> list[RoleCard]:
    """读取内容目录下的角色内容卡，按文件名稳定排序。"""
    known = {
        "id",
        "name",
        "persona",
        "data",
        "fallback_lines",
        "goals",
        "secrets",
        "context",
        "tools",
        "activation",
        "influence",
    }
    cards: list[RoleCard] = []
    for raw in _role_files(content_dir):
        cards.append(
            RoleCard(
                id=raw["id"],
                name=raw["name"],
                persona=raw["persona"],
                data={
                    **{
                        key: value
                        for key, value in raw.items()
                        if key not in known
                    },
                    **dict(raw.get("data") or {}),
                },
                fallback_lines=tuple(raw.get("fallback_lines", [])),
                goals=tuple(raw.get("goals", [])),
                secrets=tuple(raw.get("secrets", [])),
            )
        )
    return cards


def load_role_configs(content_dir: Path) -> dict[str, dict[str, Any]]:
    """读取内容目录下的角色开放配置袋，按 role_id 返回 configs。"""
    configs: dict[str, dict[str, Any]] = {}
    for raw in _role_files(content_dir):
        configs[raw["id"]] = {
            "context": dict(raw.get("context") or {}),
            "tool": dict(raw.get("tools") or {}),
            "plugin": {
                "activation": dict(raw.get("activation") or {}),
                "influence": dict(raw.get("influence") or {}),
            },
        }
    return configs


def permissions_from_cards(
    cards: list[RoleCard], configs: dict[str, dict[str, Any]] | None = None
) -> dict[tuple[str, str], dict]:
    """从角色直属配置的 plugin.influence 汇总原始 (source, target) 权限表。

    influence 是 load_role_configs 写入的资产约定，不是框架合同；这里把它
    提取成 ChannelPlan 需要的显式权限表。
    """
    permissions: dict[tuple[str, str], dict] = {}
    configs = configs or {}
    for card in cards:
        config = configs.get(card.id) or {}
        plugin_config = config.get("plugin") or {}
        influence = (
            plugin_config.get("influence", {})
            if isinstance(plugin_config, dict)
            else {}
        )
        for target, item in influence.items():
            permissions[(card.id, str(target))] = item
    return permissions


def channel_plan_from_cards(
    cards: list[RoleCard], configs: dict[str, dict[str, Any]] | None = None
) -> ChannelPlan:
    """按资产 influence 约定生成通道计划；供 demo 与场景装配使用。"""
    permissions = permissions_from_cards(cards, configs)
    plan = ChannelPlan(permissions=permissions)
    for source, target in permissions:
        plan.add(source, target, **permissions[(source, target)])
    return plan
