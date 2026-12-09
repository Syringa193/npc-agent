"""Studio 事实台账：项目初始知识 + 已记录揭示的唯一投影。

台账是 studio 游戏侧的派生状态：初始持有来自项目事实，运行期揭示由
`studio_reveal` 记录单点写入并在重启时重放。上下文插件只读台账，不持有
第二份知识；实时状态与重启重建因此必然一致。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from studio.project import FactSpec, StudioProject


class FactLedger:
    """按事实 id 维护角色知识持有关系。"""

    def __init__(
        self,
        facts: Mapping[str, FactSpec],
        known_by: Mapping[str, Iterable[str]] | None = None,
    ) -> None:
        """复制事实定义与可选初始持有关系。"""
        self._facts = dict(facts)
        self._known: dict[str, set[str]] = {}
        for fact in self._facts.values():
            self._known[fact.id] = set(fact.known_by)
        if known_by is not None:
            for fact_id, holders in known_by.items():
                self._known[fact_id] = set(holders)

    @classmethod
    def from_project(cls, project: StudioProject) -> "FactLedger":
        """从项目事实定义建立初始台账。"""
        return cls(project.fact_map())

    def facts(self) -> tuple[FactSpec, ...]:
        """按事实 id 排序返回定义。"""
        return tuple(self._facts[key] for key in sorted(self._facts))

    def knows(self, role_id: str, fact_id: str) -> bool:
        """判断角色是否已知某条事实。"""
        return role_id in self._known.get(fact_id, set())

    def holders(self, fact_id: str) -> tuple[str, ...]:
        """返回某条事实的持有者快照。"""
        return tuple(sorted(self._known.get(fact_id, set())))

    def projection(self) -> dict[str, list[str]]:
        """导出可存档的 fact_id → 持有者列表。"""
        return {
            fact_id: sorted(holders)
            for fact_id, holders in sorted(self._known.items())
        }

    def put(self, fact: FactSpec, revealed: Iterable[str] = ()) -> None:
        """新增或替换一条事实，并按项目初始知识 + 已记录揭示重建持有者。"""
        self._facts[fact.id] = fact
        self._known[fact.id] = set(fact.known_by) | set(revealed)

    def remove(self, fact_id: str) -> None:
        """删除一条事实及其持有关系；已记录的旧揭示在重放时静默跳过。"""
        self._facts.pop(fact_id, None)
        self._known.pop(fact_id, None)

    def forget_role(self, role_id: str) -> None:
        """从全部事实持有者中移除一个角色，供角色删除时清理派生知识。"""
        for holders in self._known.values():
            holders.discard(role_id)

    def reset(
        self,
        facts: Mapping[str, FactSpec],
        known_by: Mapping[str, Iterable[str]] | None = None,
    ) -> None:
        """原地替换事实与持有关系，保持外部 contributor 持有的台账引用不变。"""
        self._facts = dict(facts)
        self._known = {
            fact.id: set(fact.known_by) for fact in self._facts.values()
        }
        if known_by is not None:
            for fact_id, holders in known_by.items():
                if fact_id in self._facts:
                    self._known[fact_id] = set(holders)

    def reveal(self, fact_id: str) -> tuple[str, ...]:
        """应用一条事实的揭示，返回本次新增的持有者。

        揭示对象固定来自事实定义的 reveal_to；没有新增持有者时返回空元组，
        调用方据此决定是否追加一条可重放的揭示记录。
        """
        fact = self._facts.get(fact_id)
        if fact is None:
            raise ValueError(f"事实不存在: {fact_id}")
        holders = self._known.setdefault(fact_id, set())
        added = tuple(sorted(set(fact.reveal_to) - holders))
        holders.update(fact.reveal_to)
        return added

    def apply(self, fact_id: str, holders: Iterable[str]) -> None:
        """重放一条已记录的揭示；项目已删除的事实静默跳过。"""
        if fact_id not in self._facts:
            return
        self._known.setdefault(fact_id, set()).update(holders)
