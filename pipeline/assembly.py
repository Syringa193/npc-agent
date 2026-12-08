"""游戏会话便捷装配：组合 adapter、Pipeline、可选预设与生命周期端口。

返回的 GameSession 拥有 Pipeline/provider/预设的清理责任；adapter 只提供游戏
能力，不参与对话语义。自定义 runtime_cls 用于装配会议等主体会话运行时。
"""

from __future__ import annotations

from pathlib import Path

from conversation.role.agent.tools import ToolRegistry
from conversation.role.protocols import (
    ContextProtocol,
    ProviderProtocol,
    ResponseParser,
    ResultRouter,
    StoreProtocol,
    ToolGateway,
)
from conversation.role.store.record_store import MemoryRecordStore
from conversation.role.types import RoleWritePolicy
from conversation.runtime import SingleRuntime
from inbound.adapters import InputAdapter
from pipeline.core import Pipeline
from pipeline.adapter import GameAdapter
from pipeline.presets import install_preset, validate_preset
from pipeline.session import GameSession


def build_game_session(
    *,
    adapter: GameAdapter,
    input_adapter: InputAdapter,
    llm_provider: ProviderProtocol,
    context_builder: ContextProtocol,
    record_store: StoreProtocol | None = None,
    tool_registry: ToolRegistry | None = None,
    tool_gateway: ToolGateway | None = None,
    max_concurrent_turns: int = 4,
    llm_timeout_seconds: float | None = 20.0,
    stream_say: bool = False,
    runtime_cls: type[SingleRuntime] = SingleRuntime,
    runtime_kwargs: dict | None = None,
    response_parser: ResponseParser | None = None,
    result_router: ResultRouter | None = None,
    role_write_policy: RoleWritePolicy | None = None,
    preset: str | None = "standard",
    channel_permissions: dict | None = None,
    recovery_policy=None,
    recovery_cache_path: str | Path | None = None,
    processing_timeout_seconds: float | None = None,
    usage_pricer=None,
    max_queued_turns: int | None = None,
    queue_policy: str = "discard",
    queue_timeout_seconds: float | None = None,
    async_checkpoints: bool = False,
    **preset_overrides: bool | None,
) -> GameSession:
    """组合适配器、Pipeline 与可选默认栈，返回统一游戏会话。

    适配器同时作为 game_input/game_output；只有 start/stop 或 export/import 成对
    实现时才绑定可选端口。preset=None 表示完全显式装配，不安装任何默认组件；
    response_parser/result_router/tool_gateway 是高级装配能力，不属于角色 hooks。
    runtime_kwargs 透传 runtime_cls 的专属构造参数（如 meeting_policy）。
    预设名、组件覆盖与权限前置条件在创建 Pipeline 前整体校验，避免配置错误
    留下半装配资源。
    """
    validate_preset(preset, preset_overrides, channel_permissions)
    if record_store is None:
        record_store = MemoryRecordStore()
    pipeline = Pipeline(
        llm_provider=llm_provider,
        context_builder=context_builder,
        record_store=record_store,
        game_input=adapter,
        game_output=adapter,
        tool_registry=tool_registry,
        tool_gateway=tool_gateway,
        max_concurrent_turns=max_concurrent_turns,
        llm_timeout_seconds=llm_timeout_seconds,
        stream_say=stream_say,
        runtime_cls=runtime_cls,
        runtime_kwargs=runtime_kwargs,
        response_parser=response_parser,
        result_router=result_router,
        role_write_policy=role_write_policy,
        recovery_policy=recovery_policy,
        recovery_cache_path=recovery_cache_path,
        processing_timeout_seconds=processing_timeout_seconds,
        usage_pricer=usage_pricer,
        max_queued_turns=max_queued_turns,
        queue_policy=queue_policy,
        queue_timeout_seconds=queue_timeout_seconds,
        async_checkpoints=async_checkpoints,
    )
    stack = None
    if preset is not None:
        try:
            stack = install_preset(
                pipeline,
                preset=preset,
                channel_permissions=channel_permissions,
                **preset_overrides,
            )
        except Exception:
            # 同步装配失败无法 await runtime.close，至少释放检查点线程池。
            pipeline._role_store.close_checkpoints()
            raise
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
