"""角色历史渲染：把感知事件转换成角色视角条目。

渲染发生在历史写入时，而不是每次请求时。event_kind 描述发生了什么，
modality 描述感知通道，relation 描述目标角色与事件的关系；渲染器据此决定
lane、文本与匿名措辞。未知组合必须走 fallback，不能让历史写入失败。
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from typing import Any

from .types import HistoryEntry, HistoryObservation

RENDER_VERSION = 1
HistoryRenderer = Callable[[HistoryObservation], HistoryEntry]


def _text_of(content: Any, *, prefer_say: bool = True) -> str:
    """从开放内容中提取可渲染文本；结构化内容回退为 JSON。"""
    if isinstance(content, dict):
        if prefer_say and content.get("say") is not None:
            return str(content.get("say") or "")
        if content.get("text") is not None:
            return str(content.get("text") or "")
        if "actions" in content:
            return json.dumps(
                content.get("actions"), ensure_ascii=False, default=str
            )
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    try:
        return json.dumps(content, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return str(content)


def _source(observation: HistoryObservation) -> str:
    """返回已按匿名规则处理的来源标签。"""
    if not observation.identified:
        return "有人"
    return observation.source_id or "有人"


def _entry(
    observation: HistoryObservation,
    *,
    lane: str,
    text: str,
    renderer: str,
) -> HistoryEntry:
    """构造一条已渲染历史条目；payload 是唯一保存的内容副本。"""
    payload: dict[str, Any] = {"text": text}
    if isinstance(observation.content, dict):
        for key, value in observation.content.items():
            if key not in {
                "text",
                "say",
                "actions",
                "kind",
                "meeting_id",
                "act_id",
                "speaker_id",
                "ordinal",
                "round_no",
            }:
                payload[str(key)] = copy.deepcopy(value)
    return HistoryEntry(
        kind=observation.event_kind,
        payload=payload,
        lane=lane,
        source_id=(
            observation.source_id if observation.identified else None
        ),
        source_kind=observation.source_kind,
        trust=observation.trust,
        relation=observation.relation,
        identified=observation.identified,
        modality=observation.modality,
        turn_id=observation.turn_id,
        step=observation.step,
        event_id=observation.event_id,
        renderer=renderer,
        render_version=RENDER_VERSION,
        meta={
            key: value
            for key, value in observation.meta.items()
            if not str(key).startswith("_")
        },
    )


def _render_message(observation: HistoryObservation) -> HistoryEntry:
    """渲染通用消息：直接输入进 user，旁听/环境消息进 system。"""
    text = _text_of(observation.content, prefer_say=False)
    if observation.relation == "direct":
        if not observation.identified:
            text = f"有人给你留言：{text}"
        return _entry(
            observation, lane="user", text=text, renderer="message"
        )
    return _entry(observation, lane="system", text=text, renderer="message")


def _render_speech(observation: HistoryObservation) -> HistoryEntry:
    """渲染口头语言；直接称呼和旁听使用不同措辞。"""
    text = _text_of(observation.content)
    source = _source(observation)
    if observation.relation == "self":
        return _entry(
            observation, lane="assistant", text=text, renderer="speech"
        )
    if observation.relation == "direct":
        prefix = f"{source}对你说" if observation.identified else "有人对你说"
    else:
        prefix = f"你听到{source}说"
    return _entry(
        observation,
        lane="user",
        text=f"{prefix}：{text}",
        renderer="speech",
    )


def _action_text(observation: HistoryObservation) -> str:
    """提取动作描述文本。"""
    return _text_of(observation.content, prefer_say=False)


def _render_action_visual(observation: HistoryObservation) -> HistoryEntry:
    """渲染视觉动作；旁观者看到的是世界事实，直接目标看到的是对话事件。"""
    text = _action_text(observation)
    source = _source(observation)
    if observation.relation == "self":
        return _entry(
            observation, lane="assistant", text=f"你做了：{text}", renderer="action"
        )
    if observation.relation == "direct":
        prefix = f"{source}对你做了" if observation.identified else "有人对你做了"
        return _entry(
            observation, lane="user", text=f"{prefix}：{text}", renderer="action"
        )
    prefix = f"你看到{source}做了" if observation.identified else "你看到有人做了"
    return _entry(
        observation, lane="system", text=f"{prefix}：{text}", renderer="action"
    )


def _render_action_tactile(observation: HistoryObservation) -> HistoryEntry:
    """渲染触觉动作；不使用视觉中心措辞。"""
    text = _action_text(observation)
    source = _source(observation)
    if observation.relation == "self":
        return _entry(
            observation, lane="assistant", text=f"你做了：{text}", renderer="action"
        )
    if observation.relation == "direct":
        prefix = f"{source}碰了你" if observation.identified else "有人碰了你"
        return _entry(
            observation, lane="user", text=f"{prefix}：{text}", renderer="action"
        )
    prefix = f"你感到{source}碰了你" if observation.identified else "你感到有人碰了你"
    return _entry(
        observation, lane="system", text=f"{prefix}：{text}", renderer="action"
    )


def _render_action(observation: HistoryObservation) -> HistoryEntry:
    """渲染未声明具体感官的动作，使用中性措辞。"""
    text = _action_text(observation)
    source = _source(observation)
    if observation.relation == "self":
        return _entry(
            observation, lane="assistant", text=f"你做了：{text}", renderer="action"
        )
    if observation.relation == "direct":
        prefix = f"{source}对你做了" if observation.identified else "有人对你做了"
        return _entry(observation, lane="user", text=f"{prefix}：{text}", renderer="action")
    prefix = f"你察觉到{source}做了" if observation.identified else "你察觉到有人做了"
    return _entry(observation, lane="system", text=f"{prefix}：{text}", renderer="action")


def _render_world_event(observation: HistoryObservation) -> HistoryEntry:
    """渲染世界事件；它进入 system 事实侧，不进入对话侧。"""
    text = _text_of(observation.content, prefer_say=False)
    return _entry(observation, lane="system", text=text, renderer="world_event")


def _render_silence(observation: HistoryObservation) -> HistoryEntry:
    """渲染沉默事件；保留说话者/匿名信息。"""
    source = _source(observation)
    text = f"{source}沉默" if observation.identified else "有人沉默"
    return _entry(observation, lane="system", text=text, renderer="silence")


def _render_tool(observation: HistoryObservation) -> HistoryEntry:
    """渲染工具结果；历史中作为 tool 侧数据。"""
    return _entry(
        observation,
        lane="tool",
        text=_text_of(observation.content, prefer_say=False),
        renderer="tool_result",
    )


def _render_summary(observation: HistoryObservation) -> HistoryEntry:
    """渲染摘要；摘要属于派生内容，进入 system 侧。"""
    return _entry(
        observation,
        lane="system",
        text=_text_of(observation.content, prefer_say=False),
        renderer="summary",
    )


def _render_fallback(observation: HistoryObservation) -> HistoryEntry:
    """兜底渲染未知事件；保留结构化载荷且绝不静默丢弃。"""
    payload = json.dumps(
        observation.content, ensure_ascii=False, sort_keys=True, default=str
    )
    text = (
        "[未分类感知] "
        f"kind={observation.event_kind}; modality={observation.modality}; "
        f"relation={observation.relation}\n{payload}"
    )
    return _entry(
        observation, lane="system", text=text, renderer="fallback"
    )


class HistoryRenderers:
    """历史渲染器注册表；精确匹配优先，未知组合走必达 fallback。"""

    def __init__(self) -> None:
        """创建注册表并安装默认渲染器。"""
        self._renderers: dict[tuple[str, str], HistoryRenderer] = {}
        self._fallback: HistoryRenderer = _render_fallback
        self._install_defaults()

    def register(
        self,
        event_kind: str,
        renderer: HistoryRenderer,
        *,
        modality: str = "*",
    ) -> None:
        """注册渲染器；modality='*' 表示该 event_kind 的默认。"""
        if not callable(renderer):
            raise TypeError("history renderer 必须可调用")
        kind = str(event_kind or "*")
        channel = str(modality or "*")
        self._renderers[(kind, channel)] = renderer

    def set_fallback(self, renderer: HistoryRenderer) -> None:
        """替换全局兜底渲染器。"""
        if not callable(renderer):
            raise TypeError("history fallback 必须可调用")
        self._fallback = renderer

    def render(self, observation: HistoryObservation) -> HistoryEntry:
        """按精确、kind 默认、modality 默认、全通配、fallback 顺序渲染；异常不阻断写入。"""
        kind = observation.event_kind
        modality = observation.modality
        for key in ((kind, modality), (kind, "*"), ("*", modality), ("*", "*")):
            renderer = self._renderers.get(key)
            if renderer is None:
                continue
            try:
                entry = renderer(observation)
            except Exception as exc:  # noqa: BLE001 - 渲染失败必须降级
                return self._fallback_safe(observation, exc)
            if isinstance(entry, HistoryEntry):
                return entry
            return self._fallback_safe(
                observation, TypeError("renderer 未返回 HistoryEntry")
            )
        return self._fallback_safe(observation, None)

    def _fallback_safe(
        self, observation: HistoryObservation, error: Exception | None
    ) -> HistoryEntry:
        """调用兜底渲染器；连兜底都失败时返回最小 system 条目。"""
        if error is not None:
            meta = dict(observation.meta)
            meta["render_error"] = f"{type(error).__name__}: {error}"
            observation = HistoryObservation(
                event_kind=observation.event_kind,
                content=observation.content,
                modality=observation.modality,
                relation=observation.relation,
                identified=observation.identified,
                source_id=observation.source_id,
                source_kind=observation.source_kind,
                trust=observation.trust,
                turn_id=observation.turn_id,
                step=observation.step,
                event_id=observation.event_id,
                meta=meta,
            )
        try:
            entry = self._fallback(observation)
        except Exception:  # noqa: BLE001 - 最后一道写入保护
            entry = None
        if isinstance(entry, HistoryEntry):
            return entry
        return HistoryEntry(
            kind=observation.event_kind,
            payload={"text": "[历史渲染失败]"},
            lane="system",
            source_id=(
                observation.source_id if observation.identified else None
            ),
            source_kind=observation.source_kind,
            trust=observation.trust,
            relation=observation.relation,
            identified=observation.identified,
            modality=observation.modality,
            turn_id=observation.turn_id,
            step=observation.step,
            event_id=observation.event_id,
            renderer="fallback",
            render_version=RENDER_VERSION,
            meta={
                key: value
                for key, value in observation.meta.items()
                if not str(key).startswith("_")
            },
        )

    def _install_defaults(self) -> None:
        """安装当前内置事件/感官组合；新增组合只需继续注册。"""
        self.register("message", _render_message)
        self.register("speech", _render_speech)
        self.register("action", _render_action)
        self.register("action", _render_action_visual, modality="visual")
        self.register("action", _render_action_tactile, modality="tactile")
        self.register("world_event", _render_world_event)
        self.register("silence", _render_silence)
        self.register("tool_result", _render_tool)
        self.register("summary", _render_summary)
        self.register("*", _render_action_tactile, modality="tactile")


__all__ = ["HistoryRenderers", "RENDER_VERSION"]
