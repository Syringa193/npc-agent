"""表层插件 API：固定相位注册点，由 runtime 全权调度。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from npc_agent.conversation.plugins.tool_registry import ToolRegistry
from npc_agent.shared.actions import ActionRegistry, default_action_registry
from npc_agent.shared.events import EventStream


class PluginAPI:
    def __init__(
        self,
        *,
        events: EventStream,
        views: Any = None,
        tools: ToolRegistry | None = None,
        activation_gate: Any = None,
        initiate_gate: Any = None,
        effect_registry: Any = None,
        action_registry: ActionRegistry | None = None,
        register_graph_builder: Callable | None = None,
        register_scheduler_rule: Callable | None = None,
        register_role_runtime_factory: Callable | None = None,
        register_inbox_policy: Callable | None = None,
        register_reconcile_policy: Callable | None = None,
        register_route_middleware: Callable | None = None,
        register_delivery_handler: Callable | None = None,
        add_edge: Callable | None = None,
        remove_edge: Callable | None = None,
    ) -> None:
        self._events = events
        self._views = views
        self._tools = tools if tools is not None else ToolRegistry()
        self._activation_gate = activation_gate
        self._initiate_gate = initiate_gate
        self._effect_registry = effect_registry
        self._action_registry = (
            action_registry if action_registry is not None else default_action_registry()
        )
        self._register_graph_builder = register_graph_builder
        self._register_scheduler_rule = register_scheduler_rule
        self._register_role_runtime_factory = register_role_runtime_factory
        self._register_inbox_policy = register_inbox_policy
        self._register_reconcile_policy = register_reconcile_policy
        self._register_route_middleware = register_route_middleware
        self._register_delivery_handler = register_delivery_handler
        self._add_edge = add_edge
        self._remove_edge = remove_edge
        self._subscriptions: list[Callable[[], None]] = []
        self._registrations: list[Callable[[], None]] = []

    # -- 只读事件流 ------------------------------------------------------
    def on_event(self, event_cls: type, fn: Callable) -> Callable[[], None]:
        unsub = self._events.on_event(event_cls, fn)
        self._subscriptions.append(unsub)
        return unsub

    def on_observe(self, name: str, fn: Callable) -> Callable[[], None]:
        unsub = self._events.on_observe(name, fn)
        self._subscriptions.append(unsub)
        return unsub

    # -- 固定相位 --------------------------------------------------------
    def _track(self, handle: Callable[[], None] | None) -> None:
        if handle is not None:
            self._registrations.append(handle)

    def register_tool(self, name: str, handler: Callable) -> None:
        self._track(self._tools.register(name, handler))

    def register_activation_policy(self, policy: Callable) -> None:
        if self._activation_gate is not None:
            self._track(self._activation_gate.register(policy))

    def register_initiate_policy(self, policy: Callable) -> None:
        if self._initiate_gate is not None:
            self._track(self._initiate_gate.register(policy))

    def register_route_middleware(
        self,
        middleware: Callable,
        *,
        source_id: str | None = None,
        target_id: str | None = None,
    ) -> None:
        if self._register_route_middleware is not None:
            self._track(
                self._register_route_middleware(
                    middleware, source_id=source_id, target_id=target_id
                )
            )

    def register_delivery_handler(
        self, message_type: type, handler: Callable
    ) -> None:
        if self._register_delivery_handler is not None:
            self._track(
                self._register_delivery_handler(message_type, handler)
            )

    def add_edge(self, source_id: str, target_id: str) -> None:
        """插件可增边；注销时撤销。"""
        if self._add_edge is not None:
            self._track(self._add_edge(source_id, target_id))

    def remove_edge(self, source_id: str, target_id: str) -> None:
        """插件可删边；注销时恢复。"""
        if self._remove_edge is not None:
            self._track(self._remove_edge(source_id, target_id))

    def register_effect(
        self, kind: str, handler: Callable, description: str = ""
    ) -> None:
        if self._effect_registry is not None:
            self._track(
                self._effect_registry.register(kind, handler, description)
            )

    def register_action(self, name: str, action_cls: type) -> None:
        self._track(self._action_registry.register(name, action_cls))

    def register_graph_builder(self, builder: Callable) -> None:
        if self._register_graph_builder is not None:
            self._track(self._register_graph_builder(builder))

    def register_scheduler_rule(self, rule: Callable) -> None:
        if self._register_scheduler_rule is not None:
            self._track(self._register_scheduler_rule(rule))

    def register_role_runtime_factory(self, factory: Callable) -> None:
        if self._register_role_runtime_factory is not None:
            self._track(self._register_role_runtime_factory(factory))

    def register_inbox_policy(self, policy: Callable) -> None:
        if self._register_inbox_policy is not None:
            self._track(self._register_inbox_policy(policy))

    def register_reconcile_policy(self, policy: Callable) -> None:
        if self._register_reconcile_policy is not None:
            self._track(self._register_reconcile_policy(policy))

    # -- 只读视图 --------------------------------------------------------
    @property
    def views(self) -> Any:
        """PluginViews：roles/topology/runtimes/scheduler/events/clock 只读端口。"""
        return self._views

    @property
    def tools(self) -> ToolRegistry:
        return self._tools

    def close(self) -> None:
        for handle in reversed(self._registrations):
            handle()
        self._registrations.clear()
        for unsub in reversed(self._subscriptions):
            unsub()
        self._subscriptions.clear()
