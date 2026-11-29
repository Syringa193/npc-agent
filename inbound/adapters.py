"""输入层事件适配：把游戏 EngineEvent 展开为中性 PerceivedEvent。

收件人由游戏 resolver/audience 决定，适配器只依赖 conversation/role 合同，不依赖
runtime 或 pipeline。广播保留输入顺序且不去重；group_resolver 只对静态组成员
排序去重。显著度、紧急度等游戏语义进入开放 payload，不新增核心字段。
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, Protocol

from conversation.types import Activation, PerceivedEvent


@dataclass(frozen=True)
class EngineEvent:
    """游戏侧原始事件的中性信封，默认 NEVER，只记录不激活。

    audience 是组/区域/角色提示，由游戏 resolver 解释；需要角色回应时必须显式
    选择 AUTO/FORCE，环境广播不能借默认值意外消耗模型 token。message_role 由
    游戏声明输入呈现方式，不参与激活裁决。
    """

    source_id: str = "game"
    payload: dict[str, Any] = field(default_factory=dict)
    audience: str | None = None
    message_role: str = "system"
    activation: Activation = Activation.NEVER
    meta: dict[str, Any] = field(default_factory=dict)


class AudienceResolver(Protocol):
    """把引擎事件的受众提示解析成角色 id 列表。"""

    def __call__(self, event: EngineEvent) -> Iterable[str]:
        """返回本次事件的收件角色；顺序由解析器决定。"""
        ...


class InputAdapter(Protocol):
    """引擎事件到中性感知事件的同步适配契约。

    一个事件可展开为 0..N 条感知；目标和语义由游戏决定，框架不推断玩家动作，
    也不要求适配器做去重或激活判断。
    """

    def adapt(self, event: EngineEvent) -> list[PerceivedEvent]:
        """把一条引擎事件展开为若干角色的感知事件。"""
        ...


def direct_event(
    role_id: str,
    payload: dict[str, Any],
    *,
    source_id: str = "game",
    message_role: str = "user",
    activation: Activation = Activation.FORCE,
    meta: dict[str, Any] | None = None,
) -> PerceivedEvent:
    """把直接指向角色的开放信号适配成默认 FORCE 的感知事件。

    明确点名角色视为要求回应，因此跳过激活闸门与忙时暂缓；环境信息应使用
    EngineEvent 并显式选择 AUTO/NEVER，不能复用直接对话的强制语义。
    """
    return PerceivedEvent(
        role_id=role_id,
        payload=dict(payload),
        source_id=source_id,
        message_role=message_role,
        activation=activation,
        meta=dict(meta or {}),
    )


class BroadcastAdapter:
    """按 resolver 顺序展开广播感知，可排除发起者。

    这里不做激活判断或去重；重复收件人会产生重复观察，是否合并由游戏输入
    设计负责。exclude_source 只跳过事件 source_id，不推断真实发言者。
    """

    def __init__(
        self,
        resolver: AudienceResolver,
        *,
        exclude_source: bool = False,
    ) -> None:
        """保存收件人解析器与是否排除发起者。"""
        self._resolver = resolver
        self._exclude_source = exclude_source

    def adapt(self, event: EngineEvent) -> list[PerceivedEvent]:
        """按解析出的收件人逐个生成感知事件，不做去重。"""
        perceived: list[PerceivedEvent] = []
        for role_id in self._resolver(event):
            if self._exclude_source and role_id == event.source_id:
                continue
            perceived.append(
                PerceivedEvent(
                    role_id=role_id,
                    payload=dict(event.payload),
                    source_id=event.source_id,
                    activation=event.activation,
                    message_role=event.message_role,
                    meta=dict(event.meta),
                )
            )
        return perceived


def group_resolver(
    groups: dict[str, Iterable[str]],
    default: Iterable[str] | None = None,
) -> Callable[[EngineEvent], list[str]]:
    """把组/区域提示解析为稳定排序的收件角色列表。

    静态组成员在装配时排序去重；audience 为空时使用 default，未知值视为单个
    角色 id。该 resolver 不投递、不激活，也不推断运行时世界状态。
    """
    index = {name: sorted(set(members)) for name, members in groups.items()}
    fallback = sorted(set(default)) if default is not None else []

    def resolve(event: EngineEvent) -> list[str]:
        """把 audience 解释为稳定的收件人列表。"""
        audience = event.audience
        if audience is None:
            return list(fallback)
        if audience in index:
            return list(index[audience])
        return [audience]

    return resolve
