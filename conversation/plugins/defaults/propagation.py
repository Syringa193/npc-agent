"""简单节点间交流插件：提交后沿出边把话语作为 effect 投递给邻居。

这是可叠加的默认件；需要自定义入站事件、共享记录或多角色议程时，用
conversation/extension/meeting.py 这类替换型扩展，而不是把流程塞进本插件。

核心默认不允许内部节点交流；本插件用两条接缝实现：
- 订阅 HistoryCommitted（S6）：有台词时沿拓扑出边构造 speech effect；
- 注册 speech kind（S4）：目标节点把话语记录为观察，并按 effect.activate
  决定是否请求开工（默认 True，仍要过目标节点的激活闸门）。

传播在后台任务里投递，避免在提交事件里同步等待下游回合（防死锁）。
通配边 "*" 展开为全部成员（排除来源）。深度/预算由 ordering 插件在 meta 上
解释；本插件只把 depth+1 透传。
"""

from __future__ import annotations

from typing import Any

from conversation.types import Effect
from conversation.types import EffectResult
from conversation.types import HistoryEntry
from conversation.turn_events import HistoryCommitted


def install_propagation(api: Any, *, max_depth: int = 8) -> None:
    """注册 speech 效果与提交后的扇出；max_depth 是插件侧循环防护。"""

    def speech_handler(node, effect: Effect) -> EffectResult:
        """目标节点收到话语：记录观察，并按 effect.activate 决定开工。"""
        visible = effect.meta.get("visible") is not False
        source = effect.source_id or None
        text = str(effect.data.get("text", ""))
        description = (
            f"{source}对你说：{text}"
            if visible and source
            else f"有人对你说：{text}"
        )
        node.record_observation(
            HistoryEntry(
                "observation",
                {"kind": "heard_speech", "text": description},
                source_id=source if visible else None,
            )
        )
        return EffectResult(
            activate=effect.activate is not False, reason="speech"
        )

    api.register_effect("speech", speech_handler, "节点间话语")

    def targets_of(source_id: str) -> list[str]:
        """返回出边目标；通配边展开为全部成员（排除来源）。"""
        targets: list[str] = []
        members = api.views.topology.members()
        for edge in api.views.topology.out_edges(source_id):
            if edge.target_id == "*":
                targets.extend(m for m in members if m != source_id)
            elif edge.target_id != source_id:
                targets.append(edge.target_id)
        seen: set[str] = set()
        ordered: list[str] = []
        for target in targets:
            if target not in seen:
                seen.add(target)
                ordered.append(target)
        return ordered

    def on_commit(event: HistoryCommitted) -> None:
        """回合提交后扇出话语；空台词或超过深度预算不传播。"""
        if event.response is None or not event.response.say:
            return
        depth = int(event.meta.get("depth", 0))
        if depth >= max_depth:
            return
        for target_id in targets_of(event.role_id):
            effect = Effect(
                source_id=event.role_id,
                target_id=target_id,
                kind="speech",
                data={"text": event.response.say},
                activate=True,
                meta={
                    "turn_id": event.turn_id,
                    "depth": depth + 1,
                },
            )
            api.deliver_effect_later(effect)

    api.on_event(HistoryCommitted, on_commit)
