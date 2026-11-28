"""游戏会话便捷装配：组合 adapter、Pipeline、可选预设与生命周期端口。

返回的 GameSession 拥有 Pipeline/provider/预设的清理责任；adapter 只提供游戏
能力，不参与对话语义。自定义 runtime_cls 用于装配会议等替换型扩展。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from conversation.graph.topology import GraphTopology
from conversation.tool_registry import ToolRegistry
from conversation.role.protocols import (
    ContextPipeline,
    LLMProvider,
    MemoryStrategy,
    RoleHooksStack,
    RoleStore,
    ToolGateway,
)
from conversation.runtime import SingleRuntime
from inbound.adapters import InputAdapter
from pipeline.core import Pipeline
from pipeline.adapter import GameAdapter
from pipeline.presets import install_preset, validate_preset_overrides
from pipeline.session import GameSession


def build_game_session(
    *,
    adapter: GameAdapter,
    input_adapter: InputAdapter,
    llm_provider: LLMProvider,
    context_builder: ContextPipeline,
    role_store: RoleStore,
    topology: GraphTopology | None = None,
    tool_registry: ToolRegistry | None = None,
    max_concurrent_turns: int = 4,
    llm_timeout_seconds: float | None = 20.0,
    tool_gateway: ToolGateway | None = None,
    runtime_cls: type[SingleRuntime] = SingleRuntime,
    preset: str | None = "standard",
    memory_store: Any | None = None,
    memory_strategy: MemoryStrategy | None = None,
    hooks_factory: Callable[[RoleHooksStack | None], RoleHooksStack] | None = None,
    channel_permissions: dict | None = None,
    **preset_overrides: bool | None,
) -> GameSession:
    """组合适配器、Pipeline 与可选默认栈，返回统一游戏会话。

    适配器同时作为 game_input/game_output；只有 start/stop 或 export/import 成对
    实现时才绑定可选端口。preset=None 表示完全显式装配，不安装任何默认组件；
    预设覆盖在创建 Pipeline 前校验，避免配置错误留下半装配资源。
    """
    validate_preset_overrides(preset_overrides)
    pipeline = Pipeline(
        llm_provider=llm_provider,
        context_builder=context_builder,
        role_store=role_store,
        game_input=adapter,
        game_output=adapter,
        topology=topology,
        tool_registry=tool_registry,
        tool_gateway=tool_gateway,
        max_concurrent_turns=max_concurrent_turns,
        llm_timeout_seconds=llm_timeout_seconds,
        runtime_cls=runtime_cls,
        memory_strategy=memory_strategy,
        hooks_factory=hooks_factory,
    )
    stack = None
    if preset is not None:
        stack = install_preset(
            pipeline,
            preset=preset,
            memory_store=memory_store,
            memory_strategy=memory_strategy,
            channel_permissions=channel_permissions,
            **preset_overrides,
        )
    lifecycle = (
        adapter
        if callable(getattr(adapter, "start", None))
        and callable(getattr(adapter, "stop", None))
        else None
    )
    state_port = (
        adapter
        if callable(getattr(adapter, "export_state", None))
        and callable(getattr(adapter, "import_state", None))
        else None
    )
    return GameSession(
        pipeline,
        input_adapter=input_adapter,
        lifecycle=lifecycle,
        preset_stack=stack,
        state_port=state_port,
    )
