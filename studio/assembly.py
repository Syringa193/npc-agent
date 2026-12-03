"""Studio 会话装配：把项目、策略模板与记录流组合成可运行的 GameSession。

只做装配与启动：适配器、provider、上下文来源、通道计划与角色开放在这里完成；
编辑、提交与观测由 StudioRuntime 负责。输出动作只从 `action_result` 记录恢复，
适配器内存列表仅是实时缓存。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from conversation.role.protocols import ProviderProtocol, StoreProtocol
from inbound.adapters import BroadcastAdapter
from pipeline import GameSession, build_game_session
from pipeline.channels import ChannelPlan, apply_channel_plan
from studio.context import build_context_builder
from studio.game import StudioAdapter
from studio.ledger import FactLedger
from studio.profiles import ProfileDefinition
from studio.project import StudioProject
from studio.providers import build_provider


@dataclass(frozen=True)
class StudioAssembly:
    """一次成功装配的会话、适配器与 provider。"""

    session: GameSession
    adapter: StudioAdapter
    provider: ProviderProtocol


async def build_assembly(
    project: StudioProject,
    profile: ProfileDefinition,
    ledger: FactLedger,
    store: StoreProtocol,
    *,
    previous_state: dict[str, Any] | None = None,
) -> StudioAssembly:
    """装配并启动会话；启动失败时关闭已创建资源后再抛出。"""
    adapter = StudioAdapter(project.state, project.role_views)
    if previous_state is not None:
        adapter.import_state(previous_state)
    action_records = [record.data for record in store.read(kind="action_result")]
    if action_records:
        adapter.restore_outputs(action_records)
    provider = build_provider(
        project.provider,
        speech_only=profile.speech_only,
    )
    builder = build_context_builder(project, profile, ledger)
    channels = ChannelPlan()
    for channel in project.channels:
        channels.add(channel.source, channel.target, **channel.config)
    resolver = BroadcastAdapter(
        lambda event: [event.audience] if event.audience else []
    )
    session = build_game_session(
        adapter=adapter,
        input_adapter=resolver,
        llm_provider=provider,
        context_builder=builder,
        record_store=store,
        preset=profile.preset,
        channel_permissions=channels.permissions,
        **profile.override_dict(),
    )
    try:
        await session.start()
        await apply_channel_plan(session, channels)
        for role in project.roles:
            await session.open_role(role.to_card(), **role.to_config())
    except Exception:
        await session.stop()
        raise
    return StudioAssembly(session=session, adapter=adapter, provider=provider)
