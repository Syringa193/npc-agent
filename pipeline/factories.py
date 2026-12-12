"""宿主默认实现工厂：模型、记录存储与标准上下文来源。

这里是 pipeline 唯一允许 import role context 实现的位置；其他 pipeline 模块只
依赖合同。工厂返回合同类型，宿主不需要看到具体 provider/store/builder 类。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from conversation.role.context.builder import ContextBuilder
from conversation.role.context.sources import (
    DialogueHistory,
    GameViewContributor,
    RoleGoals,
    RolePersona,
    RoleSecrets,
    RoleStateContributor,
    SystemInstructions,
    WorldLore,
)
from conversation.role.protocols import (
    ContextContributor,
    ContextProtocol,
    ProviderProtocol,
    StoreProtocol,
)
from conversation.role.provider.retry import RetryingProvider
from conversation.role.store.record_store import (
    JsonRecordStore,
    MemoryRecordStore,
    SqliteRecordStore,
)


@dataclass(frozen=True)
class ContextSourceSet:
    """标准上下文来源集合；宿主按自己的顺序挑选与组合。"""

    instructions: ContextContributor
    lore: ContextContributor
    persona: ContextContributor
    secrets: ContextContributor
    goals: ContextContributor
    history: ContextContributor
    game_view: ContextContributor
    role_state: ContextContributor


def build_openai_provider(
    *,
    model: str | None = None,
    base_url: str | None = None,
    json_mode: bool = True,
    modalities: Iterable[str] | None = None,
    context_window: int | None = None,
    retry: bool = True,
    env_prefix: str = "NPC_LLM",
) -> ProviderProtocol:
    """按环境变量构造 OpenAI 兼容 provider；真实密钥只从环境读取。

    model/base_url 可由宿主显式覆盖，api_key 始终读取 `{env_prefix}_API_KEY`；
    缺变量或缺少可选依赖时给出明确错误。默认套一层分类重试。
    """
    resolved_base_url = base_url or os.environ.get(f"{env_prefix}_BASE_URL")
    api_key = os.environ.get(f"{env_prefix}_API_KEY")
    resolved_model = model or os.environ.get(f"{env_prefix}_MODEL")
    if not (resolved_base_url and api_key and resolved_model):
        raise ValueError(
            "openai provider 需要环境变量 "
            f"{env_prefix}_BASE_URL / {env_prefix}_API_KEY / {env_prefix}_MODEL"
        )
    from conversation.role.provider.openai import OpenAICompatProvider

    try:
        inner = OpenAICompatProvider(
            base_url=resolved_base_url,
            api_key=api_key,
            model=resolved_model,
            json_mode=json_mode,
            modalities=modalities,
            context_window=context_window,
        )
    except ImportError as exc:
        raise ValueError(
            "openai provider 需要可选依赖；请安装 npc-agent[llm]"
        ) from exc
    return RetryingProvider(inner) if retry else inner


def open_record_store(
    kind: str = "memory",
    path: str | Path | None = None,
    *,
    synchronous: str = "NORMAL",
) -> StoreProtocol:
    """按名称打开记录存储；jsonl/sqlite 需要显式路径。"""
    if kind == "memory":
        return MemoryRecordStore()
    if kind not in {"jsonl", "sqlite"}:
        raise ValueError(f"未知记录存储类型: {kind}")
    if path is None:
        raise ValueError(f"{kind} 记录存储需要显式路径")
    if kind == "jsonl":
        return JsonRecordStore(path)
    return SqliteRecordStore(path, synchronous=synchronous)


def build_context_sources(
    lore: str = "",
    *,
    instructions: ContextContributor | None = None,
) -> ContextSourceSet:
    """构造标准上下文来源；instructions 可替换为宿主自己的系统指令来源。"""
    return ContextSourceSet(
        instructions=instructions or SystemInstructions(),
        lore=WorldLore(lore),
        persona=RolePersona(),
        secrets=RoleSecrets(),
        goals=RoleGoals(),
        history=DialogueHistory(),
        game_view=GameViewContributor(),
        role_state=RoleStateContributor(),
    )


def build_context_builder(
    sources: Iterable[ContextContributor] | None = None,
) -> ContextProtocol:
    """按给定顺序注册来源，返回可直接交给 build_game_session 的上下文构建器。"""
    builder = ContextBuilder()
    for source in sources or ():
        builder.register(source)
    return builder


__all__ = [
    "ContextSourceSet",
    "build_context_builder",
    "build_context_sources",
    "build_openai_provider",
    "open_record_store",
]
