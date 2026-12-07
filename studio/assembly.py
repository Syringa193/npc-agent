"""Studio 会话装配：把项目、策略模板与记录流组合成可运行的 GameSession。

只做装配与启动：适配器、provider、上下文来源、通道计划、可选技能与角色开放在
这里完成；编辑、提交与观测由 StudioRuntime 负责。输出动作只从 `action_result`
记录恢复，适配器内存列表仅是实时缓存。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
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
from studio.providers import build_provider, build_usage_pricer


@dataclass(frozen=True)
class StudioAssembly:
    """一次成功装配的会话、适配器、provider 与可选技能插件。"""

    session: GameSession
    adapter: StudioAdapter
    provider: ProviderProtocol
    skills: Any | None = None


async def build_assembly(
    project: StudioProject,
    profile: ProfileDefinition,
    ledger: FactLedger,
    store: StoreProtocol,
    *,
    previous_state: dict[str, Any] | None = None,
    recovery_cache_path: str | Path | None = None,
    base_dir: str | Path | None = None,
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
        recovery_cache_path=recovery_cache_path,
        usage_pricer=build_usage_pricer(project.provider.pricing),
        async_checkpoints=True,
        **profile.override_dict(),
    )
    skills = None
    try:
        await session.start()
        await apply_channel_plan(session, channels)
        skills = _install_skills(project, session, base_dir=base_dir)
        for role in project.roles:
            await session.open_role(role.to_card(), **role.to_config())
    except Exception:
        try:
            if skills is not None:
                skills.close()
        finally:
            await session.stop()
        raise
    return StudioAssembly(
        session=session,
        adapter=adapter,
        provider=provider,
        skills=skills,
    )


def _install_skills(
    project: StudioProject,
    session: GameSession,
    *,
    base_dir: str | Path | None = None,
) -> Any:
    """按角色 plugin_config.skills 装配外置技能；未配置时返回 None。

    配置形状：{"roots": ["..."] 或 "root": "...", "names": ["..."]}；
    相对 roots 以项目文件所在目录为基准；names 省略表示该角色可用目录中的
    全部技能。
    """
    roots: list[str | Path] = []
    names_by_role: dict[str, tuple[str, ...] | None] = {}
    for role in project.roles:
        raw = role.plugin_config.get("skills")
        if not raw:
            continue
        raw_roots = None
        names: tuple[str, ...] | None = None
        if isinstance(raw, str):
            names = (raw,)
        elif isinstance(raw, (list, tuple)):
            names = tuple(str(item) for item in raw)
        elif isinstance(raw, dict):
            raw_roots = raw.get("roots", raw.get("root"))
            raw_names = raw.get("names")
            if isinstance(raw_names, str):
                names = (raw_names,)
            elif raw_names is not None:
                if not isinstance(raw_names, (list, tuple)):
                    raise ValueError(
                        "plugin_config.skills.names 必须是字符串或数组"
                    )
                names = tuple(str(item) for item in raw_names)
        else:
            raise ValueError("plugin_config.skills 必须是字符串、数组或对象")
        if raw_roots is not None:
            if isinstance(raw_roots, (str, Path)):
                roots.append(raw_roots)
            else:
                roots.extend(raw_roots)
        names_by_role[role.id] = names
    if not names_by_role:
        return None
    if not roots:
        raise ValueError("skills 配置需要 roots 或 root")
    base = Path(base_dir).expanduser() if base_dir is not None else None
    resolved_roots = []
    for root in roots:
        path = Path(root).expanduser()
        if base is not None and not path.is_absolute():
            path = base / path
        resolved_roots.append(path)
    from examples.skills import install_skills

    return install_skills(session, resolved_roots, roles=names_by_role)
