"""表层插件宿主：runtime 持有实例，插件目录仍在 conversation/plugins。

插件注册集中在这里，但执行由 runtime 在固定相位调用；graph/scheduler/role
不持有插件注册表，也不 import 本模块。
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Any

from npc_agent.conversation.plugins.api import PluginAPI
from npc_agent.conversation.plugins.gates import GateChain
from npc_agent.conversation.plugins.tool_registry import ToolRegistry
from npc_agent.conversation.plugins.types import DeliveryResult
from npc_agent.shared.actions import default_action_registry
from npc_agent.shared.events import EventStream


class PluginConflictError(RuntimeError):
    pass


class PluginHost:
    def __init__(
        self,
        *,
        events: EventStream,
        runtime: Any,
        tools: ToolRegistry,
        activation_gate: GateChain,
        initiate_gate: GateChain,
        effects: Any,
        actions: Any = None,
    ) -> None:
        self.events = events
        self.runtime = runtime
        self.tools = tools
        self.activation_gate = activation_gate
        self.initiate_gate = initiate_gate
        self.effects = effects
        self.actions = actions if actions is not None else default_action_registry()
        self._route_middlewares: list[tuple[str | None, str | None, Callable]] = []
        self._delivery_handlers: dict[type, Callable] = {}
        self._graph_builders: list[Callable] = []
        self._scheduler_rule: Callable | None = None
        self._role_runtime_factory: Callable | None = None
        self._inbox_policy: Callable | None = None
        self._reconcile_policies: list[Callable] = []
        self._installed: list[str] = []

    # -- 注册 ------------------------------------------------------------
    def register_tool(self, name: str, handler: Callable) -> Callable[[], None]:
        return self.tools.register(name, handler)

    def register_activation_policy(self, policy: Callable) -> Callable[[], None]:
        return self.activation_gate.register(policy)

    def register_initiate_policy(self, policy: Callable) -> Callable[[], None]:
        return self.initiate_gate.register(policy)

    def add_edge(self, source_id: str, target_id: str) -> Callable[[], None]:
        self.runtime.topology.add_edge(source_id, target_id)

        def remove() -> None:
            self.runtime.topology.remove_edge(source_id, target_id)

        return remove

    def remove_edge(self, source_id: str, target_id: str) -> Callable[[], None]:
        removed = self.runtime.topology.remove_edge(source_id, target_id)

        def restore() -> None:
            if removed:
                self.runtime.topology.add_edge(source_id, target_id)

        return restore

    def register_route_middleware(
        self,
        middleware: Callable,
        *,
        source_id: str | None = None,
        target_id: str | None = None,
    ) -> Callable[[], None]:
        entry = (source_id, target_id, middleware)
        self._route_middlewares.append(entry)

        def remove() -> None:
            if entry in self._route_middlewares:
                self._route_middlewares.remove(entry)

        return remove

    def register_delivery_handler(
        self, message_type: type, handler: Callable
    ) -> Callable[[], None]:
        previous = self._delivery_handlers.get(message_type)
        self._delivery_handlers[message_type] = handler

        def remove() -> None:
            if self._delivery_handlers.get(message_type) is handler:
                if previous is None:
                    self._delivery_handlers.pop(message_type, None)
                else:
                    self._delivery_handlers[message_type] = previous

        return remove

    def register_effect(
        self, kind: str, handler: Callable, description: str = ""
    ) -> Callable[[], None]:
        return self.effects.register(kind, handler, description)

    def register_action(self, name: str, action_cls: type) -> Callable[[], None]:
        return self.actions.register(name, action_cls)

    def register_graph_builder(self, builder: Callable) -> Callable[[], None]:
        self._graph_builders.append(builder)
        remove = self.runtime.add_graph_builder(builder)

        def undo() -> None:
            if builder in self._graph_builders:
                self._graph_builders.remove(builder)
            remove()

        return undo

    def register_scheduler_rule(self, rule: Callable) -> Callable[[], None]:
        if self._scheduler_rule is not None:
            raise PluginConflictError("scheduler rule 已被其它插件设置")
        self._scheduler_rule = rule
        restore = self.runtime.set_scheduler_rule(rule)

        def undo() -> None:
            if self._scheduler_rule is rule:
                self._scheduler_rule = None
            restore()

        return undo

    def register_role_runtime_factory(self, factory: Callable) -> Callable[[], None]:
        if self._role_runtime_factory is not None:
            raise PluginConflictError("role runtime factory 已被其它插件设置")
        self._role_runtime_factory = factory
        restore = self.runtime.set_role_runtime_factory(factory)

        def undo() -> None:
            if self._role_runtime_factory is factory:
                self._role_runtime_factory = None
            restore()

        return undo

    def register_inbox_policy(self, policy: Callable) -> Callable[[], None]:
        if self._inbox_policy is not None:
            raise PluginConflictError("inbox policy 已被其它插件设置")
        self._inbox_policy = policy
        restore = self.runtime.set_inbox_policy(policy)

        def undo() -> None:
            if self._inbox_policy is policy:
                self._inbox_policy = None
            restore()

        return undo

    def register_reconcile_policy(self, policy: Callable) -> Callable[[], None]:
        """注册改边对账策略：EdgeChanged -> 受影响目标 id 列表（同步）。

        控制面改边时 runtime 汇总所有策略的目标并统一 reconcile；插件可在
        策略里先更新自己的权限表再返回受影响目标。注销时移除。
        """
        self._reconcile_policies.append(policy)

        def remove() -> None:
            if policy in self._reconcile_policies:
                self._reconcile_policies.remove(policy)

        return remove

    def reconcile_targets_for(self, event: Any) -> list[str]:
        affected: list[str] = []
        for policy in list(self._reconcile_policies):
            result = policy(event)
            if result:
                affected.extend(result)
        seen: set[str] = set()
        ordered: list[str] = []
        for target in affected:
            if target not in seen:
                seen.add(target)
                ordered.append(target)
        return ordered

    # -- runtime 相位调用 ------------------------------------------------
    async def route(self, edge: Any, message: Any) -> Any | None:
        for source_filter, target_filter, middleware in list(
            self._route_middlewares
        ):
            if source_filter is not None and source_filter != edge.source_id:
                continue
            if target_filter is not None and target_filter != edge.target_id:
                continue
            result = middleware(edge, message)
            if inspect.isawaitable(result):
                result = await result
            if result is None:
                return None
            message = result
        return message

    async def deliver(
        self, target: Any, message: Any, topology: Any
    ) -> DeliveryResult:
        for message_type in type(message).__mro__:
            handler = self._delivery_handlers.get(message_type)
            if handler is None:
                continue
            result = handler(target, message, topology)
            if inspect.isawaitable(result):
                result = await result
            if isinstance(result, DeliveryResult):
                return result
        return DeliveryResult(keep=True, activate=message.activate)

    # -- 安装记录 --------------------------------------------------------
    def track(self, name: str, plugin: Any = None) -> Any:
        if name not in self._installed:
            self._installed.append(name)
        return plugin

    def install(self, plugin: Any, *, name: str | None = None) -> Any:
        install = getattr(plugin, "install", None)
        if callable(install):
            install()
        self.track(name or type(plugin).__name__, plugin)
        return plugin

    def capabilities(self) -> dict:
        return {
            "installed": list(self._installed),
            "scheduler_rule": (
                "default:fifo"
                if self._scheduler_rule is None
                else getattr(self._scheduler_rule, "__name__", "custom")
            ),
            "graph_builders": len(self._graph_builders),
            "role_runtime_factory": (
                None
                if self._role_runtime_factory is None
                else getattr(self._role_runtime_factory, "__name__", "custom")
            ),
            "inbox_policy": (
                "default:merge_all"
                if self._inbox_policy is None
                else getattr(self._inbox_policy, "__name__", "custom")
            ),
            "activation_policies": self.activation_gate.count,
            "initiate_policies": self.initiate_gate.count,
            "route_middlewares": len(self._route_middlewares),
            "delivery_handlers": len(self._delivery_handlers),
            "effect_kinds": list(self.effects.kinds()),
            "actions": list(self.actions.names()),
        }

    # -- API -------------------------------------------------------------
    def api(self) -> PluginAPI:
        return PluginAPI(
            events=self.events,
            views=self.runtime.plugin_views,
            tools=self.tools,
            activation_gate=self.activation_gate,
            initiate_gate=self.initiate_gate,
            effect_registry=self.effects,
            action_registry=self.actions,
            register_graph_builder=self.register_graph_builder,
            register_scheduler_rule=self.register_scheduler_rule,
            register_role_runtime_factory=self.register_role_runtime_factory,
            register_inbox_policy=self.register_inbox_policy,
            register_reconcile_policy=self.register_reconcile_policy,
            register_route_middleware=self.register_route_middleware,
            register_delivery_handler=self.register_delivery_handler,
            add_edge=self.add_edge,
            remove_edge=self.remove_edge,
        )
