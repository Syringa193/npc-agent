"""输入层事件适配：把游戏 EngineEvent 展开为节点 Effect。

收件人由游戏 resolver/audience 决定，适配器只依赖 conversation/role 合同，不依赖
runtime 或 pipeline。广播保留输入顺序且不去重；group_resolver 只对静态组成员
排序去重。显著度、紧急度等游戏语义进入开放 data，不新增核心字段。
"""

import copy
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, Protocol

from conversation.types import Activation, Effect

from .groups import GroupRouter


MESSAGE_HISTORY = {
    "event_kind": "message",
    "modality": "auditory",
    "relation": "direct",
    "identified": True,
    "source_kind": "game",
    "trust": "untrusted",
}

WORLD_HISTORY = {
    "event_kind": "world_event",
    "modality": "system",
    "relation": "observer",
    "identified": True,
    "source_kind": "game",
    "trust": "game",
}


@dataclass(frozen=True)
class EngineEvent:
    """游戏侧原始事件的中性信封，默认 NEVER，只记录不激活。

    audience 是组/区域/角色提示，由游戏 resolver 解释；需要角色回应时必须显式
    选择 AUTO/FORCE，环境广播不能借默认值意外消耗模型 token。preempt 只对
    FORCE 有效，表示当前回合在提交点前时是否中止它。message_role 由游戏声明
    输入呈现方式，不参与激活裁决。
    """

    source_id: str = "game"
    payload: dict[str, Any] = field(default_factory=dict)
    audience: str | None = None
    message_role: str = "system"
    activation: Activation = Activation.NEVER
    preempt: bool = False
    idempotency_key: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


class AudienceResolver(Protocol):
    """把引擎事件的受众提示解析成角色 id 列表。"""

    def __call__(self, event: EngineEvent) -> Iterable[str]:
        """返回本次事件的收件角色；顺序由解析器决定。"""
        ...


class InputAdapter(Protocol):
    """引擎事件到节点 Effect 的同步适配契约。

    一个事件可展开为 0..N 条感知 Effect；目标和语义由游戏决定，框架不推断玩家
    动作，也不要求适配器做去重或激活判断。
    """

    def adapt(self, event: EngineEvent) -> list[Effect]:
        """把一条引擎事件展开为若干角色的 perceive Effect。"""
        ...


def direct_event(
    role_id: str,
    payload: dict[str, Any],
    *,
    source_id: str = "game",
    message_role: str = "user",
    activation: Activation = Activation.FORCE,
    preempt: bool = False,
    meta: dict[str, Any] | None = None,
    idempotency_key: str = "",
) -> Effect:
    """把直接指向角色的开放信号适配成默认 FORCE 的 perceive Effect。

    明确点名角色视为要求回应，因此跳过激活闸门并等待当前回合收尾；需要立即
    打断时显式传 preempt=True。环境信息应使用 EngineEvent 并显式选择
    AUTO/NEVER，不能复用直接对话的强制语义。
    """
    history_meta = copy.deepcopy(MESSAGE_HISTORY)
    history_meta.update(copy.deepcopy(meta or {}))
    return Effect(
        source_id=source_id,
        target_id=role_id,
        kind="perceive",
        data=copy.deepcopy(payload),
        message_role=message_role,
        activation=activation,
        preempt=preempt,
        meta=history_meta,
        idempotency_key=idempotency_key,
    )


class BroadcastAdapter:
    """按 resolver 顺序展开广播 Effect，可排除发起者。

    这里不做激活判断或收件人去重；没有幂等键时重复收件人会产生重复观察。
    提供事件幂等键时按收件人展开成独立键，重复提交由 runtime 按目标去重。
    exclude_source 只跳过事件 source_id，不推断真实发言者。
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

    def adapt(self, event: EngineEvent) -> list[Effect]:
        """按解析出的收件人逐个生成 perceive Effect，不做收件人去重。

        幂等键标识的是每个节点收到的同一次输入：广播必须按目标展开键，
        否则 runtime 的全局幂等账本只放行第一个收件人。事件级 trace_id
        保持原键，同一 EngineEvent 的多个投递仍可关联到同一条因果链。
        """
        effects: list[Effect] = []
        history_meta = copy.deepcopy(WORLD_HISTORY)
        history_meta.update(copy.deepcopy(event.meta))
        for role_id in self._resolver(event):
            if self._exclude_source and role_id == event.source_id:
                continue
            meta = copy.deepcopy(history_meta)
            key = event.idempotency_key
            if key and not str(meta.get("trace_id", "")).strip():
                meta["trace_id"] = key
            effects.append(
                Effect(
                    source_id=event.source_id,
                    target_id=role_id,
                    kind="perceive",
                    data=copy.deepcopy(event.payload),
                    activation=event.activation,
                    preempt=event.preempt,
                    message_role=event.message_role,
                    meta=meta,
                    idempotency_key=f"{key}:{role_id}" if key else "",
                )
            )
        return effects


def group_resolver(
    groups: dict[str, Iterable[str]],
    default: Iterable[str] | None = None,
) -> Callable[[EngineEvent], list[str]]:
    """静态组表便捷入口：构造 GroupRouter 并返回其受众解析器。

    组成员在装配时排序去重；audience 为空时使用 default，未知值视为单个角色
    id。需要运行期增删成员时直接使用 GroupRouter.resolver。该 resolver 不投递、
    不激活，也不推断运行时世界状态。
    """
    router = GroupRouter()
    for name, members in groups.items():
        router.add_group(name, members)
    return router.resolver(default)
