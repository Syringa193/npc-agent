"""技能激活状态：按回合维护 active skills 与工具白名单。

状态只属于宿主插件，不写角色卡、历史或记录流；TurnStarted 会清空当前角色
的激活集合，因此下一次需要正文时必须重新读取技能。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from .catalog import SkillCatalog, SkillMeta

READ_SKILL_TOOL = "read_skill"


@dataclass(frozen=True)
class SkillActivation:
    """一次成功激活的结果，供工具与调用方读取。"""

    meta: SkillMeta
    already_active: bool = False


def _name_set(names: Iterable[str]) -> frozenset[str]:
    """把单个技能名或名称集合收敛为集合。"""
    if isinstance(names, str):
        return frozenset({names})
    return frozenset(str(name) for name in names)


class SkillRuntime:
    """按角色保存技能激活状态并计算工具白名单。"""

    def __init__(
        self,
        catalog: SkillCatalog,
        *,
        roles: Mapping[str, Iterable[str] | None] | None = None,
        max_active: int = 4,
    ) -> None:
        """绑定目录与角色授权表。

        roles=None 表示全部角色可用全部技能；映射中的 None 只放宽该角色，
        缺失角色仍然没有任何技能。
        """
        self._catalog = catalog
        self._roles = (
            None
            if roles is None
            else {
                str(role_id): (
                    None if names is None else _name_set(names)
                )
                for role_id, names in roles.items()
            }
        )
        self._max_active = max(1, int(max_active))
        self._active: dict[str, set[str]] = {}
        self._pinned: dict[str, set[str]] = {}

    @property
    def catalog(self) -> SkillCatalog:
        """返回底层技能目录。"""
        return self._catalog

    def begin_turn(self, role_id: str) -> None:
        """回合开始时清空模型激活；宿主显式激活的技能保留。"""
        self._active.pop(role_id, None)

    def clear(self) -> None:
        """清空全部角色的激活状态；插件关闭时调用。"""
        self._active.clear()
        self._pinned.clear()

    def active(self, role_id: str) -> tuple[SkillMeta, ...]:
        """返回当前已激活技能的排序元数据。

        目录重载后消失的技能名会被清理，不能继续占用 max_active 名额。
        """
        names = set(self._pinned.get(role_id, set()))
        names.update(self._active.get(role_id, set()))
        valid = {
            name for name in names if self._catalog.get(name) is not None
        }
        if valid != names:
            for bucket in (
                self._active.get(role_id),
                self._pinned.get(role_id),
            ):
                if bucket is not None:
                    bucket.intersection_update(valid)
            if not self._active.get(role_id):
                self._active.pop(role_id, None)
            if not self._pinned.get(role_id):
                self._pinned.pop(role_id, None)
        return self._catalog.metadata(valid)

    def active_names(self, role_id: str) -> tuple[str, ...]:
        """返回当前已激活技能名。"""
        return tuple(meta.name for meta in self.active(role_id))

    def available(self, role_id: str) -> tuple[SkillMeta, ...]:
        """返回该角色可访问的全部技能元数据。"""
        if self._roles is None:
            names = self._catalog.names()
        else:
            assigned = self._roles.get(role_id, frozenset())
            names = self._catalog.names() if assigned is None else assigned
        return self._catalog.metadata(names)

    def index_entries(self, role_id: str) -> tuple[SkillMeta, ...]:
        """返回可常驻索引的技能；禁止模型主动调用的技能不出现。"""
        return tuple(
            meta
            for meta in self.available(role_id)
            if not meta.disable_model_invocation
        )

    def activate(
        self, role_id: str, name: str, *, explicit: bool = False
    ) -> SkillActivation:
        """激活一个技能；模型调用与宿主显式激活共用同一状态。"""
        meta = self._catalog.get(name)
        if meta is None:
            raise ValueError(f"未知技能: {name}")
        if self._roles is None:
            assigned = self._catalog.names()
        else:
            assigned = self._roles.get(role_id, frozenset())
            if assigned is None:
                assigned = self._catalog.names()
        if name not in assigned:
            raise ValueError(f"技能未授权给角色: {name}")
        if meta.disable_model_invocation and not explicit:
            raise ValueError(f"技能只允许宿主显式激活: {name}")
        active = self._active.setdefault(role_id, set())
        pinned = self._pinned.get(role_id, set())
        if name in active or name in pinned:
            return SkillActivation(meta, already_active=True)
        if len(active) + len(pinned - active) >= self._max_active:
            raise ValueError(
                f"角色同时激活的技能不能超过 {self._max_active} 个"
            )
        active.add(name)
        if explicit:
            self._pinned.setdefault(role_id, set()).add(name)
        return SkillActivation(meta)

    def deactivate(self, role_id: str, name: str) -> None:
        """取消一个已激活技能；不存在时无操作。"""
        pinned = self._pinned.get(role_id)
        if pinned is not None:
            pinned.discard(name)
            if not pinned:
                self._pinned.pop(role_id, None)
        active = self._active.get(role_id)
        if active is not None:
            active.discard(name)
            if not active:
                self._active.pop(role_id, None)

    def allowed_tools(self, role_id: str) -> frozenset[str] | None:
        """返回当前技能声明的工具并集；没有声明时返回 None。"""
        declared = [
            meta.allowed_tools
            for meta in self.active(role_id)
            if meta.allowed_tools is not None
        ]
        if not declared:
            return None
        allowed: set[str] = {READ_SKILL_TOOL}
        for tools in declared:
            allowed.update(tools)
        return frozenset(allowed)


__all__ = ["READ_SKILL_TOOL", "SkillActivation", "SkillRuntime"]
