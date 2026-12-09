"""文本规则示例插件：input/output/prompt 三个现有接缝的装配。

input 走 inbound middleware（只覆盖 submit 路径；高层 GameSession 动词可直接调用
`transform_input`），output 走 precommit（提交前改写，历史保存改写后的台词），
prompt 走 after_context_build（只改本轮 prompt 视图，不改权威历史）。
"""

from __future__ import annotations

import copy
from dataclasses import replace
from typing import Any, Protocol

from conversation.role.types import (
    AssembledContext,
    HistoryEntry,
    RolePatch,
    RoleUpdate,
)
from conversation.types import PreparedStep

from .rules import TextRules


class TextRulesHost(Protocol):
    """文本规则装配所需的最小宿主面；Pipeline 满足。"""

    def make_api(self) -> Any:
        """创建表层插件注册 API。"""
        ...

    def make_role_hooks_api(self) -> Any:
        """创建角色钩子注册 API。"""
        ...

    def interface_api(self) -> Any:
        """创建接口层注册 API。"""
        ...


class TextRulesPlugin:
    """把规则表绑定到三个接缝，并提供可手动调用的输入变换。"""

    def __init__(self, host: TextRulesHost, rules: TextRules) -> None:
        """保存宿主与规则表。"""
        self._host = host
        self._rules = rules
        self._api = None
        self._hooks = None
        self._interface = None
        self._installed = False

    @property
    def installed(self) -> bool:
        """返回插件是否已安装且未关闭。"""
        return self._installed

    def install(self) -> "TextRulesPlugin":
        """注册 input/output/prompt 三类变换；可重复调用。"""
        if self._installed:
            return self
        try:
            self._api = self._host.make_api()
            self._api.register_precommit_policy(self._precommit)
            self._hooks = self._host.make_role_hooks_api()
            self._hooks.on_after_context_build(self._after_context_build)
            self._interface = self._host.interface_api()
            self._interface.on_inbound_middleware(self._inbound)
        except Exception:
            self.close()
            raise
        self._installed = True
        return self

    def close(self) -> None:
        """逆序撤销三个接缝上的注册。"""
        for handle in (self._interface, self._hooks, self._api):
            close = getattr(handle, "close", None)
            if callable(close):
                close()
        self._interface = None
        self._hooks = None
        self._api = None
        self._installed = False

    def transform_input(self, text: str) -> str:
        """供宿主高层动词在提交前显式调用的输入变换。"""
        return self._rules.apply(text, "input")

    def _precommit(self, step: PreparedStep) -> PreparedStep:
        """提交前同步改写交付台词与历史补丁中的 assistant 台词。"""
        commands = step.product.commands
        patch = step.product.role_patch
        say = commands.say
        transformed_say = (
            self._rules.apply(say, "output") if say is not None else say
        )
        new_patch = self._transform_patch(patch)
        if transformed_say == say and new_patch == patch:
            return step
        if transformed_say != say:
            commands = replace(commands, say=transformed_say)
        product = replace(
            step.product, commands=commands, role_patch=new_patch
        )
        return replace(step, product=product)

    def _transform_patch(self, patch: RolePatch) -> RolePatch:
        """只改写历史补丁中 role=self 的 assistant 台词。"""
        updates: list[RoleUpdate] = []
        changed = False
        for update in patch.updates:
            if update.field != "history":
                updates.append(update)
                continue
            value = update.value
            if isinstance(value, HistoryEntry):
                replaced = self._transform_entry(value)
                changed = changed or replaced != value
                updates.append(replace(update, value=replaced))
                continue
            if isinstance(value, (list, tuple)):
                entries = [self._transform_entry(entry) for entry in value]
                changed = changed or entries != list(value)
                updates.append(replace(update, value=type(value)(entries)))
                continue
            updates.append(update)
        return replace(patch, updates=tuple(updates)) if changed else patch

    def _transform_entry(self, entry: HistoryEntry) -> HistoryEntry:
        """对一条 assistant 历史条目应用输出规则。"""
        if entry.lane != "assistant":
            return entry
        text = entry.payload.get("text")
        if not isinstance(text, str):
            return entry
        transformed = self._rules.apply(text, "output")
        if transformed == text:
            return entry
        payload = dict(entry.payload)
        payload["text"] = transformed
        return replace(entry, payload=payload)

    def _after_context_build(
        self, context, assembled: AssembledContext
    ) -> AssembledContext:
        """只改本轮 prompt 视图中的消息文本。"""
        blocks = [
            replace(
                block,
                messages=tuple(
                    self._rules.apply_messages(block.messages, "prompt")
                ),
            )
            for block in assembled.blocks
        ]
        trigger = tuple(
            self._rules.apply_messages(assembled.trigger, "prompt")
        )
        return AssembledContext(
            blocks, trigger=trigger, plan=assembled.plan
        )

    def _inbound(self, event: object) -> object | None:
        """变换 Effect/EngineEvent/dict 的文本载荷；其他信号原样放行。"""
        data = getattr(event, "data", None)
        if isinstance(data, dict) and isinstance(data.get("text"), str):
            changed = copy.deepcopy(data)
            changed["text"] = self._rules.apply(data["text"], "input")
            return replace(event, data=changed)
        payload = getattr(event, "payload", None)
        if isinstance(payload, dict) and isinstance(
            payload.get("text"), str
        ):
            changed = copy.deepcopy(payload)
            changed["text"] = self._rules.apply(payload["text"], "input")
            return replace(event, payload=changed)
        if isinstance(event, dict) and isinstance(event.get("text"), str):
            changed = copy.deepcopy(event)
            changed["text"] = self._rules.apply(event["text"], "input")
            return changed
        return None


def install_text_rules(
    host: TextRulesHost, rules: TextRules
) -> TextRulesPlugin:
    """创建并立即安装文本规则插件；返回可关闭实例。"""
    return TextRulesPlugin(host, rules).install()


__all__ = [
    "TextRulesHost",
    "TextRulesPlugin",
    "install_text_rules",
]
