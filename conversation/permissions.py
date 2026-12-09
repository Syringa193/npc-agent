"""通道权限解析：由 graph 路由与 effect guard 共用的无状态辅助。"""

from __future__ import annotations

from typing import Any


def parse_permission(data: dict | None) -> dict:
    """解析通道权限；缺省拒绝激活，非法可见性与写权限按关闭处理。"""
    data = data if isinstance(data, dict) else {}
    visible = data.get("visible", True)
    if not isinstance(visible, bool):
        visible = False
    can_activate = data.get("can_activate", False)
    if not isinstance(can_activate, bool):
        can_activate = False
    writes = data.get("writes", ())
    if isinstance(writes, str):
        writes = (writes,)
    elif not isinstance(writes, (list, tuple, set, frozenset)):
        writes = ()
    max_effects = _non_negative_int(data.get("max_effects", 2))
    return {
        "visible": visible,
        "can_activate": can_activate,
        "writes": frozenset(
            kind for kind in writes if isinstance(kind, str) and kind
        ),
        "max_effects": max_effects,
    }


def _non_negative_int(value: Any) -> int:
    """解析非负整数配置；布尔、浮点小数与非法值一律按 0。"""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float):
        return max(0, int(value)) if value.is_integer() else 0
    if isinstance(value, str):
        try:
            return max(0, int(value))
        except ValueError:
            return 0
    return 0


def permission_for(
    permissions: dict[tuple[str, str], dict], source: str, target: str
) -> dict | None:
    """按精确边优先、源通配边回退查找通道权限。"""
    exact = permissions.get((source, target))
    if exact is not None:
        return exact
    return permissions.get((source, "*"))


__all__ = ["parse_permission", "permission_for"]
