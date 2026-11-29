"""效果机制：注册表、通用 codec、默认守卫与角色卡更新处理器。

Effect/EffectCodec/EffectHandler/EffectTarget 等合同在 conversation/types.py；
本文件只拥有效果注册机制和默认实现：可声明白名单与 codec 由注册项自己拥有，
可信游戏/插件 effect 默认绕过模型 guard，guard 只约束带 origin_turn_id 的效果。
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from conversation.types import (
    Activation,
    Effect,
    EffectCodec,
    EffectDrop,
    EffectHandler,
    EffectResult,
    EffectTarget,
)
from conversation.turn_events import TurnAborted, TurnCompleted, TurnSettled


@dataclass(frozen=True)
class GenericEffectCodec:
    """通用效果 codec：保留 target/message_role/activation/reason/data 信封。

    模型只能声明 NEVER 或 AUTO；FORCE 是外部权威输入，不允许由模型效果绕过
    激活策略。省略 activation 时按 NEVER 处理，message_role 默认 system。
    """

    def parse(self, item: dict[str, Any]) -> Effect:
        """解析通用效果信封，专属字段进入 data。"""
        if not isinstance(item, dict):
            raise ValueError("效果必须是对象")
        target = item.get("target", item.get("target_id"))
        reason = item.get("reason", "")
        if not isinstance(target, str) or not target:
            raise ValueError("效果 target 必须是非空字符串")
        if not isinstance(reason, str):
            raise ValueError("效果 reason 必须是字符串")
        message_role = item.get("message_role", "system")
        if message_role not in ("user", "system"):
            raise ValueError("效果 message_role 必须是 user/system")
        raw_activation = item.get("activation", Activation.NEVER.value)
        try:
            activation = Activation(raw_activation)
        except (TypeError, ValueError) as exc:
            raise ValueError("效果 activation 必须是 never/auto") from exc
        if activation is Activation.FORCE:
            raise ValueError("模型效果不能声明 FORCE 激活")
        known = {
            "kind",
            "target",
            "target_id",
            "message_role",
            "activation",
            "reason",
            "data",
        }
        extra = {key: value for key, value in item.items() if key not in known}
        explicit = item.get("data")
        if isinstance(explicit, dict):
            extra = {**explicit, **extra}
        return Effect(
            source_id="",
            target_id=target,
            kind=str(item.get("kind", "")),
            reason=reason,
            data=extra,
            message_role=message_role,
            activation=activation,
        )

    def schema(self) -> dict[str, Any]:
        """返回通用效果信封 schema。"""
        return {
            "type": "object",
            "properties": {
                "kind": {"type": "string"},
                "target": {"type": "string"},
                "message_role": {
                    "type": "string",
                    "enum": ["user", "system"],
                    "default": "system",
                },
                "activation": {
                    "type": "string",
                    "enum": [Activation.NEVER.value, Activation.AUTO.value],
                    "default": Activation.NEVER.value,
                },
                "reason": {"type": "string"},
                "data": {"type": "object"},
            },
            "required": ["kind", "target"],
        }


class EffectRegistry:
    """按 kind 分发效果，并控制模型可声明集合与解析 codec。

    只有 declarable kind 能进入 LLM schema/解析白名单；codec 必须返回一致的 kind。
    未知 kind 返回 None，handler 可同步或异步，撤销注册恢复旧 handler/codec/标记。
    """

    def __init__(self) -> None:
        """创建处理器表、描述表与可声明集合。"""
        self._handlers: dict[str, EffectHandler] = {}
        self._descriptions: dict[str, str] = {}
        self._declarable: set[str] = set()
        self._codecs: dict[str, EffectCodec] = {}

    def register(
        self,
        kind: str,
        handler: EffectHandler,
        description: str = "",
        *,
        declarable: bool = False,
        codec: EffectCodec | None = None,
    ) -> Callable[[], None]:
        """注册效果处理器与可选 codec，返回撤销函数。"""
        prev_handler = self._handlers.get(kind)
        prev_desc = self._descriptions.get(kind)
        prev_declarable = kind in self._declarable
        prev_codec = self._codecs.get(kind)
        self._handlers[kind] = handler
        self._descriptions[kind] = description or kind
        if codec is None:
            self._codecs.pop(kind, None)
        else:
            self._codecs[kind] = codec
        if declarable:
            self._declarable.add(kind)
        else:
            self._declarable.discard(kind)

        def remove() -> None:
            """撤销本次注册并恢复旧处理器、codec 与可声明标记。"""
            if self._handlers.get(kind) is handler:
                if prev_handler is None:
                    self._handlers.pop(kind, None)
                    self._descriptions.pop(kind, None)
                else:
                    self._handlers[kind] = prev_handler
                    self._descriptions[kind] = prev_desc
                if prev_codec is None:
                    self._codecs.pop(kind, None)
                else:
                    self._codecs[kind] = prev_codec
                if prev_declarable:
                    self._declarable.add(kind)
                else:
                    self._declarable.discard(kind)

        return remove

    def kinds(self) -> tuple[str, ...]:
        """返回排序后的全部已知效果 kind（观测用）。"""
        return tuple(sorted(self._descriptions))

    def declarable_kinds(self) -> tuple[str, ...]:
        """返回允许 LLM 声明的效果 kind（提示词与解析器共用）。"""
        return tuple(sorted(self._declarable))

    def parse_declarable(self, kind: str, item: dict[str, Any]) -> Effect:
        """用该 kind 的 codec 解析模型效果；未注册 codec 时用通用信封。"""
        if kind not in self._declarable:
            raise ValueError(f"未知内部效果: {kind}")
        codec = self._codecs.get(kind) or GenericEffectCodec()
        effect = codec.parse(item)
        if effect.kind != kind:
            raise ValueError("效果 codec 返回了不一致的 kind")
        return effect

    def schemas(self) -> dict[str, dict[str, Any]]:
        """返回全部可声明效果的 JSON schema。"""
        return {
            kind: (self._codecs.get(kind) or GenericEffectCodec()).schema()
            for kind in sorted(self._declarable)
        }

    async def apply(
        self, node: EffectTarget, effect: Effect
    ) -> EffectResult | None:
        """应用效果；未知 kind 返回 None，异步 handler 在此等待。"""
        handler = self._handlers.get(effect.kind)
        if handler is None:
            return None
        result = handler(node, effect)
        if inspect.isawaitable(result):
            result = await result
        return result


def default_effect_registry() -> EffectRegistry:
    """核心空注册表；内置 kind 由 runtime 装配时注册，语义 kind 由插件注册。"""
    return EffectRegistry()


class EffectGuardPlugin:
    """限制模型声明效果的写入种类与来源/目标/回合配额。

    只约束带 origin_turn_id 的 Turn 内效果，可信游戏/插件 effect 直接 bypass；
    TurnCompleted/Aborted 都会释放该回合已用配额，失败路径不能永久占用额度。
    """

    def __init__(self, *, permissions: dict[tuple[str, str], dict]) -> None:
        """保存通道权限表与已使用配额。"""
        self._permissions = permissions
        self._used: dict[tuple[str, str, str], int] = {}

    def install(self, api: Any) -> None:
        """注册效果路由守卫与回合结束清理。"""
        api.register_route_middleware(self._route)
        api.on_event(TurnCompleted, self._release)
        api.on_event(TurnAborted, self._release)
        api.on_event(TurnSettled, self._release)

    def _permission(self, source: str, target: str) -> dict | None:
        """取精确权限条目；不存在时回退到该源的通配权限。"""
        return self._permissions.get((source, target)) or self._permissions.get(
            (source, "*")
        )

    def _route(self, effect: Effect) -> Effect | EffectDrop:
        """拒绝越权 kind 或超配额效果；可信效果直接放行。"""
        origin_turn_id = str(effect.meta.get("origin_turn_id", ""))
        if not origin_turn_id:
            return effect
        permission = self._permission(effect.source_id, effect.target_id)
        if permission is None or effect.kind not in permission["writes"]:
            return EffectDrop(effect, "effect_not_allowed")
        key = (effect.source_id, effect.target_id, origin_turn_id)
        used = self._used.get(key, 0)
        if used >= permission["max_effects"]:
            return EffectDrop(effect, "too_many_effects")
        self._used[key] = used + 1
        return effect

    def _release(self, event: Any) -> None:
        """回合结束后释放该回合的来源效果配额。"""
        turn_id = event.turn_id
        for key in [key for key in self._used if key[2] == turn_id]:
            self._used.pop(key, None)


UPDATE_CARD = "update_card"


def install_card_updates(api: Any) -> None:
    """注册 update_card 效果；卡字段白名单由角色域决定。"""

    def update(node: EffectTarget, effect: Effect) -> EffectResult:
        """把卡更新载荷交给角色域门面，返回生效字段名。"""
        if node.role_view is None:
            return EffectResult(False, "missing_role")
        applied = node.update_card(dict(effect.data))
        return EffectResult(False, "card_updated", applied or ())

    api.register_effect(UPDATE_CARD, update, "更新角色卡（角色域白名单）")


__all__ = [
    "EffectGuardPlugin",
    "EffectRegistry",
    "GenericEffectCodec",
    "UPDATE_CARD",
    "default_effect_registry",
    "install_card_updates",
]
