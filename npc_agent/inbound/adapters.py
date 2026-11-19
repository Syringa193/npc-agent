"""输入层事件适配：引擎事件 -> 中性 PerceivedEvent。

框架不假设游戏里什么是"玩家说话"：开发者决定把哪些动作/话语作为哪种
PerceivedEvent 传进来。这里提供：
- EngineEvent：游戏交给适配器的中性原始事件（audience 是组/区域/角色提示）；
- InputAdapter：适配器协议（一个引擎事件 -> 0..N 个角色的感知事件）；
- direct_event：单角色"直接指向"的最简助手；
- BroadcastAdapter + group_resolver：区域/组广播参考件。

目标由游戏决定（resolver/audience），框架不去重：重复收件人会产生重复
感知事件，是否合并由开发者的建图与输入设计负责。适配器只在 inbound 层，
不依赖 conversation/pipeline；产物 PerceivedEvent 经 submit_batch 进入。
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, Protocol

from npc_agent.shared.inputs import EventKind, PerceivedEvent


@dataclass(frozen=True)
class EngineEvent:
    """游戏侧原始事件的中性信封；语义由游戏定义，适配器负责展开成感知。

    audience 是收件提示（组名/区域 id/角色 id），由 resolver 解释；为空时
    由 resolver 决定默认收件人。kind 沿用 PerceivedEvent 的 kind 语义。
    """

    kind: str
    source_id: str
    text: str = ""
    audience: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)
    salience: float | None = None
    llm_worthy: bool = True


class InputAdapter(Protocol):
    """引擎事件 -> 中性感知事件列表。一个事件可被 0..N 个角色感知。"""

    def adapt(self, event: EngineEvent) -> list[PerceivedEvent]: ...


def direct_event(
    role_id: str,
    text: str,
    *,
    source_id: str = "game",
    salience: float = 1.0,
) -> PerceivedEvent:
    """把一条直接指向角色的事件（对话、动作等由游戏定义）适配成中性事件。"""
    return PerceivedEvent(
        role_id=role_id,
        kind=EventKind.DIRECT_ADDRESS,
        description=text,
        source_id=source_id,
        salience=salience,
    )


class BroadcastAdapter:
    """参考广播适配器：按 resolver 把一条引擎事件展开给多个角色。

    resolver 决定谁感知（游戏权威）；exclude_source=True 时跳过事件发起者
    （说话者不把自己当作外部感知）。不做激活判断、不去重。
    """

    def __init__(
        self,
        resolver: Callable[[EngineEvent], Iterable[str]],
        *,
        exclude_source: bool = False,
    ) -> None:
        self._resolver = resolver
        self._exclude_source = exclude_source

    def adapt(self, event: EngineEvent) -> list[PerceivedEvent]:
        perceived: list[PerceivedEvent] = []
        for role_id in self._resolver(event):
            if self._exclude_source and role_id == event.source_id:
                continue
            perceived.append(
                PerceivedEvent(
                    role_id=role_id,
                    kind=event.kind,
                    description=event.text,
                    source_id=event.source_id,
                    payload=dict(event.payload),
                    salience=event.salience,
                    llm_worthy=event.llm_worthy,
                )
            )
        return perceived


def group_resolver(
    groups: dict[str, Iterable[str]],
    default: Iterable[str] | None = None,
) -> Callable[[EngineEvent], list[str]]:
    """组/区域索引 resolver：audience 命中组 -> 成员；否则当作单个角色 id。

    audience 为空时用 default（缺省无人）。成员顺序稳定（排序），便于回放。
    """
    index = {name: sorted(set(members)) for name, members in groups.items()}
    fallback = sorted(set(default)) if default is not None else []

    def resolve(event: EngineEvent) -> list[str]:
        audience = event.audience
        if audience is None:
            return list(fallback)
        if audience in index:
            return list(index[audience])
        return [audience]

    return resolve