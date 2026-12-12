"""Studio 的声明式项目合同：角色、通道、事实、场景、故事树与回放脚本。"""

from __future__ import annotations

import copy
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pipeline import Activation, RoleCard

PROFILE_NAMES = ("speech", "reactive", "causal", "full")
PROJECT_MODES = ("game", "narrative")
SCRIPT_VERBS = ("receive", "announce", "tell", "notify", "ask", "speak", "say")
BEAT_VERBS = (*SCRIPT_VERBS, "environment", "end")

# 每个动词的固定控制面：激活、默认呈现、默认来源。可覆盖的只有来源与呈现；
# 激活由动词语义决定，脚本里写错会在加载期拒绝。
_SCRIPT_VERB_DEFAULTS: dict[str, tuple[Activation, str, str]] = {
    "receive": (Activation.AUTO, "user", "player"),
    "announce": (Activation.NEVER, "system", "world"),
    "tell": (Activation.NEVER, "system", "game"),
    "notify": (Activation.AUTO, "system", "game"),
    "ask": (Activation.FORCE, "user", "player"),
    "speak": (Activation.FORCE, "system", "game"),
    "say": (Activation.NEVER, "system", ""),
}


def parse_activation(value: Any, label: str = "activation") -> Activation:
    """把 Studio 配置或 HTTP 输入解析为激活三态。"""
    if isinstance(value, Activation):
        return value
    if not isinstance(value, str):
        raise ValueError(f"{label} 必须是 never/auto/force")
    try:
        return Activation(value.lower())
    except ValueError as exc:
        raise ValueError(f"{label} 必须是 never/auto/force") from exc


@dataclass(frozen=True)
class ProviderSpec:
    """模型或脚本 provider 的项目配置。"""

    kind: str = "mock"
    model: str = "mock"
    modalities: tuple[str, ...] = ()
    context_window: int | None = None
    responses: tuple[str, ...] = ()
    temperature: float = 0.7
    pricing: dict[str, dict[str, float]] = field(default_factory=dict)


@dataclass(frozen=True)
class RoleSpec:
    """Studio 中可编辑的角色定义。"""

    id: str
    name: str = ""
    persona: str = ""
    goals: tuple[str, ...] = ()
    data: dict[str, Any] = field(default_factory=dict)
    context: dict[str, Any] = field(default_factory=dict)
    tools: dict[str, Any] = field(default_factory=dict)
    plugin_config: dict[str, Any] = field(default_factory=dict)

    def to_card(self) -> RoleCard:
        """转换为框架角色内容卡；剧情秘密统一由事实台账管理。"""
        return RoleCard(
            id=self.id,
            name=self.name or self.id,
            persona=self.persona,
            data=copy.deepcopy(self.data),
            goals=self.goals,
        )

    def to_config(self) -> dict[str, Any]:
        """转换为框架角色的开放 configs 配置袋。"""
        return {
            "configs": {
                "context": copy.deepcopy(self.context),
                "tool": copy.deepcopy(self.tools),
                "plugin": copy.deepcopy(self.plugin_config),
            }
        }


@dataclass(frozen=True)
class ChannelSpec:
    """一条显式的角色通道及权限配置。"""

    source: str
    target: str
    config: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class StageNode:
    """舞台上的一个角色节点，位置使用画布的百分比坐标。"""

    role_id: str
    x: float = 50.0
    y: float = 50.0

    def to_dict(self) -> dict[str, Any]:
        """导出节点位置。"""
        return {"role_id": self.role_id, "x": self.x, "y": self.y}


@dataclass(frozen=True)
class StageSpec:
    """项目级舞台布局：背景色与角色站位；缺省位置由界面自动排布。"""

    background: str = ""
    nodes: tuple[StageNode, ...] = ()

    def node_map(self) -> dict[str, StageNode]:
        """返回角色 id 到舞台节点的索引。"""
        return {node.role_id: node for node in self.nodes}

    def to_dict(self) -> dict[str, Any]:
        """导出舞台布局。"""
        return {
            "background": self.background,
            "nodes": [node.to_dict() for node in self.nodes],
        }


@dataclass(frozen=True)
class FactSpec:
    """一条可逐步揭示的中性事实。"""

    id: str
    text: str
    public_version: str = ""
    known_by: tuple[str, ...] = ()
    reveal_to: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """导出事实定义。"""
        return {
            "id": self.id,
            "text": self.text,
            "public_version": self.public_version,
            "known_by": list(self.known_by),
            "reveal_to": list(self.reveal_to),
            "tags": list(self.tags),
        }


@dataclass(frozen=True)
class EventSpec:
    """一个可复用、可手动触发的环境事件模板。"""

    id: str
    name: str = ""
    kind: str = "environment"
    text: str = ""
    description: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    audience: tuple[str, ...] = ()
    reply_audience: tuple[str, ...] = ()
    activation: Activation = Activation.NEVER
    message_role: str = "system"
    source_id: str = "world"
    whisper: bool = False
    max_depth: int | None = 0
    speech_activation: Activation = Activation.NEVER
    interrupt: bool = False
    patch: dict[str, dict[str, Any]] = field(default_factory=dict)
    reveals: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class SceneEndCondition:
    """场景自动结束条件：某条事实被指定角色或任意角色知晓。"""

    fact_id: str
    role_id: str = ""


@dataclass(frozen=True)
class RoundSpec:
    """场景内的一个回合：按顺序执行的一组最小节拍。

    回合只负责推进节奏与分组；节拍仍是作者可单独定位、单独执行的最小
    时刻。空回合允许存在，推进时会直接跳过。
    """

    label: str = ""
    beats: tuple["ScriptStep", ...] = ()


@dataclass(frozen=True)
class SceneSpec:
    """一个对话场景：参与者、按回合组织的节拍与场景级事实揭示。"""

    id: str
    name: str
    description: str = ""
    participants: tuple[str, ...] = ()
    rounds: tuple[RoundSpec, ...] = ()
    end_when: tuple[SceneEndCondition, ...] = ()
    reveals: tuple[str, ...] = ()


@dataclass(frozen=True)
class StoryNode:
    """故事树节点：引用一个场景，并可用幕/章标签参与故事分组。"""

    id: str
    scene_id: str
    act: str = ""
    chapter: str = ""
    note: str = ""


@dataclass(frozen=True)
class StoryEdge:
    """故事树分支：从 source 节点指向 target 节点；label 是分支名。"""

    id: str
    source: str
    target: str
    label: str = "继续"
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class StoryTree:
    """一个项目唯一的故事树；根到叶的路径就是一条故事线。

    树只表达结构：节点引用可复用场景，边表达先后与分支。场景和节拍的
    内容仍由 SceneSpec 持有，运行游标由 Studio 运行时单独保存。
    """

    root_id: str = ""
    nodes: tuple[StoryNode, ...] = ()
    edges: tuple[StoryEdge, ...] = ()

    def node_map(self) -> dict[str, StoryNode]:
        """返回节点 id 到定义的索引。"""
        return {node.id: node for node in self.nodes}

    def edge_map(self) -> dict[str, StoryEdge]:
        """返回边 id 到定义的索引。"""
        return {edge.id: edge for edge in self.edges}

    def out_edges(self, node_id: str) -> tuple[StoryEdge, ...]:
        """返回某节点的出边，按声明顺序排列。"""
        return tuple(edge for edge in self.edges if edge.source == node_id)

    def path_to(self, node_id: str) -> list[str] | None:
        """返回根到目标节点的唯一路径；目标不存在或不可达时返回 None。"""
        if node_id not in self.node_map():
            return None
        parents = {edge.target: edge.source for edge in self.edges}
        path = [node_id]
        while path[-1] != self.root_id:
            parent = parents.get(path[-1])
            if parent is None:
                return None
            path.append(parent)
        path.reverse()
        return path


@dataclass(frozen=True)
class ScriptStep:
    """自动回放中的一条高层对话动词及其可选控制面。

    target 是输入接收者或广播范围；targets 只用于 say 的听众；
    audience 是目标角色回应时对下一层听众的定向约束；whisper 在 say 中
    让说话者匿名，在其他动词中让目标角色的回应匿名。
    """

    verb: str = "receive"
    target: str = "all"
    text: str = ""
    speaker: str = ""
    targets: tuple[str, ...] = ()
    audience: tuple[str, ...] = ()
    note: str = ""
    message_role: str = "user"
    source_id: str = "player"
    activation: Activation = Activation.AUTO
    interrupt: bool = False
    whisper: bool = False
    max_depth: int | None = 0
    speech_activation: Activation = Activation.NEVER
    reveals: tuple[str, ...] = ()
    event_id: str = ""


@dataclass(frozen=True)
class StudioProject:
    """一个可独立运行、编辑和回放的 Studio 项目。"""

    name: str
    mode: str = "game"
    profile: str = "reactive"
    description: str = ""
    provider: ProviderSpec = field(default_factory=ProviderSpec)
    lore: str = ""
    state: dict[str, Any] = field(default_factory=dict)
    role_views: dict[str, dict[str, Any]] = field(default_factory=dict)
    roles: tuple[RoleSpec, ...] = ()
    channels: tuple[ChannelSpec, ...] = ()
    stage: StageSpec = field(default_factory=StageSpec)
    facts: tuple[FactSpec, ...] = ()
    events: tuple[EventSpec, ...] = ()
    scenes: tuple[SceneSpec, ...] = ()
    story_tree: StoryTree = field(default_factory=StoryTree)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "StudioProject":
        """校验并构造项目；错误信息面向配置文件使用者。"""
        root = _dict(data, "project")
        name = _text(root.get("name"), "project.name")
        if not name:
            raise ValueError("project.name 不能为空")
        mode = _text(root.get("mode", "game"), "project.mode")
        if mode not in PROJECT_MODES:
            raise ValueError(f"未知项目模式: {mode}")
        profile = _text(root.get("profile", "reactive"), "project.profile")
        if profile not in PROFILE_NAMES:
            raise ValueError(f"未知策略模板: {profile}")
        roles = tuple(_role(item) for item in _list(root.get("roles", []), "roles"))
        _unique_ids(roles, "role")
        role_ids = {role.id for role in roles}
        channels = tuple(
            _channel(item) for item in _list(root.get("channels", []), "channels")
        )
        seen_channels: set[tuple[str, str]] = set()
        for channel in channels:
            if channel.source == channel.target:
                raise ValueError(f"通道不能连接角色到自身: {channel.source}")
            if channel.source not in role_ids or channel.target not in role_ids:
                raise ValueError(
                    f"通道 {channel.source} -> {channel.target} 引用了未知角色"
                )
            pair = (channel.source, channel.target)
            if pair in seen_channels:
                raise ValueError(
                    f"重复的通道: {channel.source} -> {channel.target}"
                )
            seen_channels.add(pair)
        stage = _stage(root.get("stage", {}), role_ids)
        facts = tuple(_fact(item) for item in _list(root.get("facts", []), "facts"))
        _unique_ids(facts, "fact")
        fact_ids = {fact.id for fact in facts}
        for fact in facts:
            _known_roles(fact.known_by, role_ids, f"fact {fact.id}.known_by")
            _known_roles(fact.reveal_to, role_ids, f"fact {fact.id}.reveal_to")
        events = tuple(
            _event(item) for item in _list(root.get("events", []), "events")
        )
        _unique_ids(events, "event")
        event_ids = {event.id for event in events}
        for event in events:
            _known_roles(
                event.audience, role_ids, f"event {event.id}.audience"
            )
            _known_roles(
                event.reply_audience,
                role_ids,
                f"event {event.id}.reply_audience",
            )
            _known_roles(event.patch, role_ids, f"event {event.id}.patch")
            _known_ids(event.reveals, fact_ids, f"event {event.id}.reveals")
            for role_id, patch in event.patch.items():
                if not isinstance(patch, dict):
                    raise ValueError(
                        f"event {event.id}.patch.{role_id} 必须是对象"
                    )
        scenes = tuple(
            _scene(item) for item in _list(root.get("scenes", []), "scenes")
        )
        _unique_ids(scenes, "scene")
        scene_ids = {scene.id for scene in scenes}
        for scene in scenes:
            _known_roles(
                scene.participants, role_ids, f"scene {scene.id}.participants"
            )
            _known_ids(scene.reveals, fact_ids, f"scene {scene.id}.reveals")
            for round_index, round_item in enumerate(scene.rounds, start=1):
                for beat_index, beat in enumerate(
                    round_item.beats, start=1
                ):
                    label = (
                        f"scene {scene.id}.rounds[{round_index}]"
                        f".beats[{beat_index}]"
                    )
                    _validate_step_refs(
                        beat, role_ids, fact_ids, event_ids, label
                    )
                    if beat.verb == "say" and profile == "speech":
                        raise ValueError(
                            "speech 模板未安装传播组件，场景节拍不能使用 say"
                        )
            _validate_scene_end(scene, role_ids, fact_ids)
        if "story" in root:
            raise ValueError(
                "project.story 已移除，请改用 story_tree；"
                "旧项目可运行 python -m studio migrate 转换"
            )
        story_tree = _story_tree(root.get("story_tree", {}))
        _validate_story_tree(story_tree, scene_ids)
        provider = _provider(root.get("provider", {}))
        role_views = _dict(root.get("role_views", {}), "role_views")
        for role_id, view in role_views.items():
            if role_id not in role_ids:
                raise ValueError(f"role_views 包含未知角色: {role_id}")
            if not isinstance(view, dict):
                raise ValueError(f"role_views.{role_id} 必须是对象")
        return cls(
            name=name,
            mode=mode,
            profile=profile,
            description=_text(root.get("description", ""), "project.description"),
            provider=provider,
            lore=_text(root.get("lore", ""), "project.lore"),
            state=_dict(root.get("state", {}), "project.state"),
            role_views=copy.deepcopy(role_views),
            roles=roles,
            channels=channels,
            stage=stage,
            facts=facts,
            events=events,
            scenes=scenes,
            story_tree=story_tree,
        )

    def to_dict(self) -> dict[str, Any]:
        """导出为可编辑的 JSON 兼容字典。"""
        provider = {
            "kind": self.provider.kind,
            "model": self.provider.model,
            "responses": list(self.provider.responses),
            "temperature": self.provider.temperature,
            "pricing": copy.deepcopy(self.provider.pricing),
        }
        if self.provider.modalities:
            provider["modalities"] = list(self.provider.modalities)
        if self.provider.context_window is not None:
            provider["context_window"] = self.provider.context_window
        return {
            "name": self.name,
            "mode": self.mode,
            "profile": self.profile,
            "description": self.description,
            "provider": provider,
            "lore": self.lore,
            "state": copy.deepcopy(self.state),
            "role_views": copy.deepcopy(self.role_views),
            "roles": [
                {
                    "id": role.id,
                    "name": role.name,
                    "persona": role.persona,
                    "goals": list(role.goals),
                    "data": copy.deepcopy(role.data),
                    "context": copy.deepcopy(role.context),
                    "tools": copy.deepcopy(role.tools),
                    "plugin_config": copy.deepcopy(role.plugin_config),
                }
                for role in self.roles
            ],
            "channels": [
                {
                    "source": channel.source,
                    "target": channel.target,
                    **copy.deepcopy(channel.config),
                }
                for channel in self.channels
            ],
            "stage": self.stage.to_dict(),
            "facts": [
                {
                    "id": fact.id,
                    "text": fact.text,
                    "public_version": fact.public_version,
                    "known_by": list(fact.known_by),
                    "reveal_to": list(fact.reveal_to),
                    "tags": list(fact.tags),
                }
                for fact in self.facts
            ],
            "events": [_event_dict(event) for event in self.events],
            "scenes": [
                {
                    "id": scene.id,
                    "name": scene.name,
                    "description": scene.description,
                    "participants": list(scene.participants),
                    "rounds": [
                        {
                            "label": round_item.label,
                            "beats": [
                                _step_dict(beat)
                                for beat in round_item.beats
                            ],
                        }
                        for round_item in scene.rounds
                    ],
                    "end_when": [
                        {
                            "fact_id": condition.fact_id,
                            "role_id": condition.role_id,
                        }
                        for condition in scene.end_when
                    ],
                    "reveals": list(scene.reveals),
                }
                for scene in self.scenes
            ],
            "story_tree": {
                "root_id": self.story_tree.root_id,
                "nodes": [
                    {
                        "id": node.id,
                        "scene_id": node.scene_id,
                        "act": node.act,
                        "chapter": node.chapter,
                        "note": node.note,
                    }
                    for node in self.story_tree.nodes
                ],
                "edges": [
                    {
                        "id": edge.id,
                        "source": edge.source,
                        "target": edge.target,
                        "label": edge.label,
                        "data": copy.deepcopy(edge.data),
                    }
                    for edge in self.story_tree.edges
                ],
            },
        }

    def role_map(self) -> dict[str, RoleSpec]:
        """返回角色 id 到定义的索引。"""
        return {role.id: role for role in self.roles}

    def event_map(self) -> dict[str, EventSpec]:
        """返回事件 id 到定义的索引。"""
        return {event.id: event for event in self.events}

    def scene_map(self) -> dict[str, SceneSpec]:
        """返回场景 id 到定义的索引。"""
        return {scene.id: scene for scene in self.scenes}

    def fact_map(self) -> dict[str, FactSpec]:
        """返回事实 id 到定义的索引。"""
        return {fact.id: fact for fact in self.facts}


def load_project(
    path: str | Path, *, migrate_legacy: bool = True
) -> StudioProject:
    """从项目文件或包含 project.json 的目录加载项目。

    旧版线性 `story` 与平铺 `beats` 在加载时自动迁移一次：先复制为
    `project.json.bak`，再按当前 schema 原子写回。迁移失败时保留原文件并
    抛出原始错误，调用方仍可按错误卡片展示。
    """
    import json
    import shutil
    from pathlib import Path

    source = Path(path)
    if source.is_dir():
        source = source / "project.json"
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"项目文件不存在: {source}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"项目 JSON 解析失败: {source}:{exc.lineno}:{exc.msg}"
        ) from exc
    if migrate_legacy and needs_migration(data):
        from studio.migrate import migrate_project_data

        project = StudioProject.from_dict(migrate_project_data(data))
        backup = source.with_name(source.name + ".bak")
        if not backup.exists():
            shutil.copy2(source, backup)
        save_project(project, source)
        return project
    return StudioProject.from_dict(data)


def needs_migration(data: Any) -> bool:
    """判断项目是否仍带旧故事线或旧版平铺节拍。"""
    if not isinstance(data, dict):
        return False
    if "story" in data and "story_tree" not in data:
        return True
    scenes = data.get("scenes", [])
    if not isinstance(scenes, list):
        return False
    return any(
        isinstance(scene, dict) and "beats" in scene
        for scene in scenes
    )


def save_project(project: StudioProject, path: str | Path) -> None:
    """把项目原子写入目标文件所在的目录。"""
    import json
    import os
    import tempfile
    from pathlib import Path

    target = Path(path)
    if target.is_dir():
        target = target / "project.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(project.to_dict(), ensure_ascii=False, indent=2) + "\n"
    handle, temporary = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=target.parent
    )
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _dict(value: Any, label: str) -> dict[str, Any]:
    """要求值是字典并返回独立副本。"""
    if not isinstance(value, dict):
        raise ValueError(f"{label} 必须是对象")
    return copy.deepcopy(value)


def _list(value: Any, label: str) -> list[Any]:
    """要求值是列表。"""
    if not isinstance(value, list):
        raise ValueError(f"{label} 必须是数组")
    return value


def _text(value: Any, label: str) -> str:
    """要求值是字符串。"""
    if not isinstance(value, str):
        raise ValueError(f"{label} 必须是字符串")
    return value


def _flag(value: Any, label: str) -> bool:
    """要求值必须是布尔。"""
    if not isinstance(value, bool):
        raise ValueError(f"{label} 必须是布尔值")
    return value


def _text_tuple(value: Any, label: str) -> tuple[str, ...]:
    """把字符串或字符串数组收敛为元组。"""
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{label} 必须是字符串或字符串数组")
    return tuple(value)


def _provider(value: Any) -> ProviderSpec:
    """解析 provider 配置。"""
    data = _dict(value, "provider")
    kind = _text(data.get("kind", "mock"), "provider.kind")
    if kind not in {"mock", "scripted", "openai"}:
        raise ValueError(f"未知 provider: {kind}")
    modalities = _text_tuple(data.get("modalities", []), "provider.modalities")
    unknown_modalities = set(modalities) - {
        "text",
        "image",
        "audio",
        "tool_use",
    }
    if unknown_modalities:
        raise ValueError(
            f"provider.modalities 含未知能力: {sorted(unknown_modalities)}"
        )
    raw_window = data.get("context_window")
    if raw_window is None:
        context_window = None
    elif (
        isinstance(raw_window, bool)
        or not isinstance(raw_window, int)
        or raw_window <= 0
    ):
        raise ValueError("provider.context_window 必须是正整数")
    else:
        context_window = raw_window
    responses = _text_tuple(data.get("responses", []), "provider.responses")
    if kind == "scripted" and not responses:
        raise ValueError("scripted provider 至少需要一条 responses")
    raw_temperature = data.get("temperature", 0.7)
    if isinstance(raw_temperature, bool) or not isinstance(
        raw_temperature, (int, float)
    ):
        raise ValueError("provider.temperature 必须是数字")
    temperature = float(raw_temperature)
    if not 0.0 <= temperature <= 2.0:
        raise ValueError("provider.temperature 必须在 0 到 2 之间")
    return ProviderSpec(
        kind=kind,
        model=_text(
            data.get("model", "" if kind == "openai" else kind),
            "provider.model",
        ),
        modalities=modalities,
        context_window=context_window,
        responses=responses,
        temperature=temperature,
        pricing=_pricing(data.get("pricing", {})),
    )


def _pricing(value: Any) -> dict[str, dict[str, float]]:
    """解析按模型划分的每百万 token 价格表；空表表示不计算成本。"""
    data = _dict(value, "provider.pricing")
    prices: dict[str, dict[str, float]] = {}
    allowed = {
        "input_per_million",
        "output_per_million",
        "cache_read_per_million",
        "cache_write_per_million",
    }
    for model, raw in data.items():
        if not isinstance(model, str) or not model.strip():
            raise ValueError("provider.pricing 的模型名必须是非空字符串")
        if not isinstance(raw, dict):
            raise ValueError(f"provider.pricing[{model}] 必须是对象")
        unknown = set(raw) - allowed
        if unknown:
            raise ValueError(
                f"provider.pricing[{model}] 含未知字段: {sorted(unknown)}"
            )
        entry: dict[str, float] = {}
        for key, amount in raw.items():
            if isinstance(amount, bool) or not isinstance(
                amount, (int, float)
            ):
                raise ValueError(
                    f"provider.pricing[{model}].{key} 必须是非负数"
                )
            if amount < 0:
                raise ValueError(
                    f"provider.pricing[{model}].{key} 必须是非负数"
                )
            entry[key] = float(amount)
        prices[model] = entry
    return prices


def _role(value: Any) -> RoleSpec:
    """解析单个角色。"""
    data = _dict(value, "role")
    role_id = _text(data.get("id"), "role.id")
    _safe_id(role_id, "role.id")
    return RoleSpec(
        id=role_id,
        name=_text(data.get("name", role_id), f"role {role_id}.name"),
        persona=_text(data.get("persona", ""), f"role {role_id}.persona"),
        goals=_text_tuple(data.get("goals", []), f"role {role_id}.goals"),
        data=_dict(data.get("data", {}), f"role {role_id}.data"),
        context=_dict(data.get("context", {}), f"role {role_id}.context"),
        tools=_dict(data.get("tools", {}), f"role {role_id}.tools"),
        plugin_config=_dict(
            data.get("plugin_config", {}), f"role {role_id}.plugin_config"
        ),
    )


def _channel(value: Any) -> ChannelSpec:
    """解析单条通道。"""
    data = _dict(value, "channel")
    source = _text(data.get("source"), "channel.source")
    target = _text(data.get("target"), "channel.target")
    config = {
        key: copy.deepcopy(item)
        for key, item in data.items()
        if key not in {"source", "target"}
    }
    return ChannelSpec(source=source, target=target, config=config)


def _stage(value: Any, role_ids: set[str]) -> StageSpec:
    """解析舞台布局，拒绝未知角色与越界坐标。"""
    data = _dict(value, "stage")
    background = _text(data.get("background", ""), "stage.background")
    if background and not re.fullmatch(r"#[0-9a-fA-F]{6}", background):
        raise ValueError("stage.background 必须是 #RRGGBB 颜色或留空")
    nodes: list[StageNode] = []
    seen: set[str] = set()
    for item in _list(data.get("nodes", []), "stage.nodes"):
        entry = _dict(item, "stage.nodes[]")
        role_id = _text(entry.get("role_id"), "stage.nodes[].role_id")
        if role_id not in role_ids:
            raise ValueError(f"stage.nodes 引用了未知角色: {role_id}")
        if role_id in seen:
            raise ValueError(f"stage.nodes 重复的角色: {role_id}")
        seen.add(role_id)
        nodes.append(
            StageNode(
                role_id=role_id,
                x=_coord(entry.get("x"), f"stage.nodes.{role_id}.x"),
                y=_coord(entry.get("y"), f"stage.nodes.{role_id}.y"),
            )
        )
    return StageSpec(background=background, nodes=tuple(nodes))


def _coord(value: Any, label: str) -> float:
    """校验画布百分比坐标。"""
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or not 0 <= float(value) <= 100
    ):
        raise ValueError(f"{label} 必须是 0 到 100 之间的数字")
    return float(value)


def _fact(value: Any) -> FactSpec:
    """解析单条事实。"""
    data = _dict(value, "fact")
    fact_id = _text(data.get("id"), "fact.id")
    _safe_id(fact_id, "fact.id")
    text = _text(data.get("text"), f"fact {fact_id}.text")
    if not text:
        raise ValueError(f"fact {fact_id}.text 不能为空")
    return FactSpec(
        id=fact_id,
        text=text,
        public_version=_text(
            data.get("public_version", ""), f"fact {fact_id}.public_version"
        ),
        known_by=_text_tuple(data.get("known_by", []), f"fact {fact_id}.known_by"),
        reveal_to=_text_tuple(data.get("reveal_to", []), f"fact {fact_id}.reveal_to"),
        tags=_text_tuple(data.get("tags", []), f"fact {fact_id}.tags"),
    )


def _event(value: Any) -> EventSpec:
    """解析一个可复用环境事件。"""
    data = _dict(value, "event")
    event_id = _text(data.get("id"), "event.id")
    _safe_id(event_id, "event.id")
    kind = _text(data.get("kind", "environment"), f"event {event_id}.kind")
    if not kind:
        raise ValueError(f"event {event_id}.kind 不能为空")
    activation = parse_activation(
        data.get("activation", "never"), f"event {event_id}.activation"
    )
    message_role = _text(
        data.get("message_role", "system"), f"event {event_id}.message_role"
    )
    if message_role not in {"user", "system"}:
        raise ValueError(f"event {event_id}.message_role 必须是 user 或 system")
    source_id = _text(
        data.get("source_id", "world"), f"event {event_id}.source_id"
    )
    if not source_id:
        raise ValueError(f"event {event_id}.source_id 不能为空")
    interrupt = _flag(
        data.get("interrupt", False), f"event {event_id}.interrupt"
    )
    if interrupt and activation is not Activation.FORCE:
        raise ValueError(
            f"event {event_id}.interrupt 仅允许与 activation=force 搭配"
        )
    reply_audience = _text_tuple(
        data.get("reply_audience", []), f"event {event_id}.reply_audience"
    )
    whisper = _flag(data.get("whisper", False), f"event {event_id}.whisper")
    if whisper and not reply_audience:
        raise ValueError(
            f"event {event_id}.whisper 需要同时指定 reply_audience"
        )
    raw_patch = _dict(data.get("patch", {}), f"event {event_id}.patch")
    patch: dict[str, dict[str, Any]] = {}
    for role_id, fields in raw_patch.items():
        if not isinstance(role_id, str) or not role_id:
            raise ValueError(f"event {event_id}.patch 的角色键必须是非空字符串")
        if not isinstance(fields, dict):
            raise ValueError(
                f"event {event_id}.patch.{role_id} 必须是对象"
            )
        patch[role_id] = copy.deepcopy(fields)
    return EventSpec(
        id=event_id,
        name=_text(data.get("name", event_id), f"event {event_id}.name"),
        kind=kind,
        text=_text(data.get("text", ""), f"event {event_id}.text"),
        description=_text(
            data.get("description", ""), f"event {event_id}.description"
        ),
        data=_dict(data.get("data", {}), f"event {event_id}.data"),
        audience=_text_tuple(
            data.get("audience", []), f"event {event_id}.audience"
        ),
        reply_audience=reply_audience,
        activation=activation,
        message_role=message_role,
        source_id=source_id,
        whisper=whisper,
        max_depth=_optional_non_negative_int(
            data.get("max_depth", 0), f"event {event_id}.max_depth"
        ),
        speech_activation=parse_activation(
            data.get("speech_activation", "never"),
            f"event {event_id}.speech_activation",
        ),
        interrupt=interrupt,
        patch=patch,
        reveals=_text_tuple(
            data.get("reveals", []), f"event {event_id}.reveals"
        ),
        tags=_text_tuple(data.get("tags", []), f"event {event_id}.tags"),
    )


def _scene(value: Any) -> SceneSpec:
    """解析一个场景及其回合、结束条件与场景级事实揭示。"""
    data = _dict(value, "scene")
    scene_id = _text(data.get("id"), "scene.id")
    _safe_id(scene_id, "scene.id")
    if "beats" in data:
        raise ValueError(
            f"scene {scene_id}.beats 已移除，请改用 rounds；"
            "旧项目可运行 python -m studio migrate 转换"
        )
    rounds = tuple(
        _round(item, scene_id, index)
        for index, item in enumerate(
            _list(data.get("rounds", []), f"scene {scene_id}.rounds"), start=1
        )
    )
    return SceneSpec(
        id=scene_id,
        name=_text(data.get("name", scene_id), f"scene {scene_id}.name"),
        description=_text(
            data.get("description", ""), f"scene {scene_id}.description"
        ),
        participants=_text_tuple(
            data.get("participants", []), f"scene {scene_id}.participants"
        ),
        rounds=rounds,
        end_when=tuple(
            _scene_end_condition(item, scene_id, index)
            for index, item in enumerate(
                _list(
                    data.get("end_when", []),
                    f"scene {scene_id}.end_when",
                ),
                start=1,
            )
        ),
        reveals=_text_tuple(
            data.get("reveals", []), f"scene {scene_id}.reveals"
        ),
    )


def _round(value: Any, scene_id: str, index: int) -> RoundSpec:
    """解析场景中的一个回合。"""
    data = _dict(value, f"scene {scene_id}.rounds[{index}]")
    label = _text(
        data.get("label", ""), f"scene {scene_id}.rounds[{index}].label"
    )
    beats = tuple(
        parse_script_step(item)
        for item in _list(
            data.get("beats", []), f"scene {scene_id}.rounds[{index}].beats"
        )
    )
    return RoundSpec(label=label, beats=beats)


def _scene_end_condition(
    value: Any, scene_id: str, index: int
) -> SceneEndCondition:
    """解析一条场景自动结束条件。"""
    label = f"scene {scene_id}.end_when[{index}]"
    data = _dict(value, label)
    fact_id = _text(data.get("fact_id"), f"{label}.fact_id")
    if not fact_id:
        raise ValueError(f"{label}.fact_id 不能为空")
    role_id = _text(data.get("role_id", ""), f"{label}.role_id")
    return SceneEndCondition(fact_id=fact_id, role_id=role_id)


def _story_tree(value: Any) -> StoryTree:
    """解析故事树；空对象表示空树。"""
    data = _dict(value, "story_tree")
    return StoryTree(
        root_id=_text(data.get("root_id", ""), "story_tree.root_id"),
        nodes=tuple(
            _story_node(item)
            for item in _list(data.get("nodes", []), "story_tree.nodes")
        ),
        edges=tuple(
            _story_edge(item)
            for item in _list(data.get("edges", []), "story_tree.edges")
        ),
    )


def _story_node(value: Any) -> StoryNode:
    """解析故事树节点。"""
    data = _dict(value, "story node")
    node_id = _text(data.get("id"), "story_tree node.id")
    _safe_id(node_id, "story_tree node.id")
    scene_id = _text(data.get("scene_id"), "story_tree node.scene_id")
    if not scene_id:
        raise ValueError("story_tree node.scene_id 不能为空")
    return StoryNode(
        id=node_id,
        scene_id=scene_id,
        act=_text(data.get("act", ""), "story_tree node.act"),
        chapter=_text(data.get("chapter", ""), "story_tree node.chapter"),
        note=_text(data.get("note", ""), "story_tree node.note"),
    )


def _story_edge(value: Any) -> StoryEdge:
    """解析故事树分支。"""
    data = _dict(value, "story edge")
    edge_id = _text(data.get("id"), "story_tree edge.id")
    _safe_id(edge_id, "story_tree edge.id")
    source = _text(data.get("source"), "story_tree edge.source")
    target = _text(data.get("target"), "story_tree edge.target")
    if not source or not target:
        raise ValueError("story_tree edge.source/target 不能为空")
    return StoryEdge(
        id=edge_id,
        source=source,
        target=target,
        label=_text(data.get("label", "继续"), "story_tree edge.label"),
        data=_dict(data.get("data", {}), "story_tree edge.data"),
    )


def _validate_story_tree(tree: StoryTree, scene_ids: set[str]) -> None:
    """校验严格树结构、场景引用与分支命名。"""
    if not tree.nodes:
        if tree.root_id:
            raise ValueError(f"故事树根节点不存在: {tree.root_id}")
        if tree.edges:
            raise ValueError("空故事树不能包含边")
        return
    node_ids: set[str] = set()
    for node in tree.nodes:
        if node.id in node_ids:
            raise ValueError(f"重复的故事节点 id: {node.id}")
        node_ids.add(node.id)
        if node.scene_id not in scene_ids:
            raise ValueError(
                f"故事节点 {node.id} 引用了未知场景: {node.scene_id}"
            )
    if tree.root_id not in node_ids:
        raise ValueError(f"故事树根节点不存在: {tree.root_id}")
    edge_ids: set[str] = set()
    parents: dict[str, str] = {}
    for edge in tree.edges:
        if edge.id in edge_ids:
            raise ValueError(f"重复的故事边 id: {edge.id}")
        edge_ids.add(edge.id)
        if edge.source not in node_ids:
            raise ValueError(f"故事边 {edge.id} 的起点不存在: {edge.source}")
        if edge.target not in node_ids:
            raise ValueError(f"故事边 {edge.id} 的终点不存在: {edge.target}")
        if edge.target == tree.root_id:
            raise ValueError("故事根节点不能有入边")
        if edge.target in parents:
            raise ValueError(
                f"故事节点 {edge.target} 有多个父节点: "
                f"{parents[edge.target]} 与 {edge.source}"
            )
        parents[edge.target] = edge.source
    for node in tree.nodes:
        out_edges = tree.out_edges(node.id)
        if len(out_edges) <= 1:
            continue
        labels: set[str] = set()
        for edge in out_edges:
            if not edge.label.strip():
                raise ValueError(
                    f"故事节点 {node.id} 有多个分支时每条边都需要 label"
                )
            if edge.label in labels:
                raise ValueError(
                    f"故事节点 {node.id} 的分支 label 重复: {edge.label}"
                )
            labels.add(edge.label)
    visited: set[str] = set()
    active: set[str] = set()

    def visit(node_id: str) -> None:
        """深度优先检查全局环。"""
        if node_id in active:
            raise ValueError(f"故事树存在环: {node_id}")
        if node_id in visited:
            return
        active.add(node_id)
        for edge in tree.out_edges(node_id):
            visit(edge.target)
        active.discard(node_id)
        visited.add(node_id)

    for node in tree.nodes:
        visit(node.id)
    reachable: set[str] = set()
    stack = [tree.root_id]
    while stack:
        node_id = stack.pop()
        if node_id in reachable:
            continue
        reachable.add(node_id)
        stack.extend(edge.target for edge in tree.out_edges(node_id))
    unreachable = sorted(node_ids - reachable)
    if unreachable:
        raise ValueError(f"故事树存在从根不可达的节点: {', '.join(unreachable)}")


def parse_script_step(value: Any) -> ScriptStep:
    """解析一条对话步骤或环境节拍，并拒绝动词语义不支持的参数。"""
    data = _dict(value, "script step")
    if "verb" not in data:
        raise ValueError("script.verb 不能为空")
    verb = _text(data["verb"], "script.verb")
    if verb not in BEAT_VERBS:
        raise ValueError(f"未知脚本动词: {verb}")
    if verb == "end":
        unexpected = set(data) - {"verb", "note"}
        if unexpected:
            raise ValueError(
                "end 节拍只支持 note，不支持字段: "
                + ", ".join(sorted(unexpected))
            )
        return ScriptStep(
            verb="end",
            note=_text(data.get("note", ""), "script.note"),
        )
    if verb == "environment":
        unexpected = set(data) - {"verb", "event_id", "note"}
        if unexpected:
            raise ValueError(
                "environment 节拍只支持 event_id 与 note，不支持字段: "
                + ", ".join(sorted(unexpected))
            )
        if data.get("event_id") is None:
            raise ValueError("environment 节拍需要 event_id")
        event_id = _text(data.get("event_id"), "script.event_id")
        if not event_id:
            raise ValueError("environment 节拍需要 event_id")
        return ScriptStep(
            verb="environment",
            event_id=event_id,
            note=_text(data.get("note", ""), "script.note"),
        )
    if "event_id" in data:
        raise ValueError("event_id 只用于 environment 节拍")
    default_activation, default_role, default_source = _SCRIPT_VERB_DEFAULTS[verb]
    activation = parse_activation(
        data.get("activation", default_activation.value), "script.activation"
    )
    if verb in {"tell", "notify", "ask", "speak"} and activation is not default_activation:
        raise ValueError(
            f"script 动词 {verb} 固定使用 activation={default_activation.value}"
        )
    target = _text(data.get("target", "all"), "script.target")
    if not target:
        raise ValueError("script.target 不能为空")
    speaker = _text(data.get("speaker", ""), "script.speaker")
    targets = _text_tuple(data.get("targets", []), "script.targets")
    audience = _text_tuple(data.get("audience", []), "script.audience")
    note = _text(data.get("note", ""), "script.note")
    text = _text(data.get("text", ""), "script.text")
    if verb == "speak":
        if text and not note:
            note = text
        text = ""
    elif not text:
        raise ValueError("script.text 不能为空")
    if note and verb != "speak":
        raise ValueError("script.note 只用于 speak")
    message_role = _text(
        data.get("message_role", default_role), "script.message_role"
    )
    if message_role not in {"user", "system"}:
        raise ValueError("script.message_role 必须是 user 或 system")
    source_id = _text(data.get("source_id", default_source), "script.source_id")
    if not source_id and verb != "say":
        raise ValueError("script.source_id 不能为空")
    interrupt = _flag(data.get("interrupt", False), "script.interrupt")
    whisper = _flag(data.get("whisper", False), "script.whisper")
    max_depth = data.get(
        "max_depth", None if verb == "tell" else 0
    )
    if max_depth is not None and (
        isinstance(max_depth, bool)
        or not isinstance(max_depth, int)
        or max_depth < 0
    ):
        raise ValueError("script.max_depth 必须是非负整数")
    speech_activation = parse_activation(
        data.get(
            "speech_activation", "auto" if verb == "tell" else "never"
        ),
        "script.speech_activation",
    )
    if verb == "say":
        if target != "all":
            raise ValueError("say 的听众使用 targets，target 保持 all")
        if audience:
            raise ValueError("say 不支持 audience，请使用 targets")
    else:
        if speaker or targets:
            raise ValueError("speaker 与 targets 只用于 say")
        if audience and verb not in {
            "receive",
            "notify",
            "ask",
            "speak",
            "announce",
        }:
            raise ValueError(f"script 动词 {verb} 不支持 audience")
    if whisper and verb not in {
        "receive",
        "notify",
        "ask",
        "speak",
        "announce",
        "say",
    }:
        raise ValueError(f"script 动词 {verb} 不支持 whisper")
    if whisper and not audience and verb != "say":
        raise ValueError("whisper 需要同时指定 audience")
    if interrupt and verb not in {"receive", "ask", "speak", "announce", "say"}:
        raise ValueError(f"script 动词 {verb} 不支持 interrupt")
    if interrupt and activation is not Activation.FORCE:
        raise ValueError("interrupt 仅允许与 activation=force 搭配")
    if verb == "tell" and (
        max_depth is not None or speech_activation is not Activation.AUTO
    ):
        raise ValueError("tell 不支持 max_depth 或 speech_activation")
    return ScriptStep(
        verb=verb,
        target=target,
        text=text,
        speaker=speaker,
        targets=targets,
        audience=audience,
        note=note,
        message_role=message_role,
        source_id=source_id,
        activation=activation,
        interrupt=interrupt,
        whisper=whisper,
        max_depth=max_depth,
        speech_activation=speech_activation,
        reveals=_text_tuple(data.get("reveals", []), "script.reveals"),
    )


def _validate_step_refs(
    step: ScriptStep,
    role_ids: set[str],
    fact_ids: set[str],
    event_ids: set[str],
    label: str,
) -> None:
    """校验一个对话步骤、环境节拍或结束时刻引用到的项目对象。"""
    if step.verb == "end":
        return
    if step.verb == "environment":
        if step.event_id not in event_ids:
            raise ValueError(f"{label} 引用了未知事件: {step.event_id}")
        return
    if step.target not in {"all", *role_ids}:
        raise ValueError(f"{label}.target 不存在: {step.target!r}")
    if step.verb in {"tell", "notify", "ask", "speak"} and step.target == "all":
        raise ValueError(f"{label} 的动词 {step.verb} 需要具体目标角色")
    _known_roles(step.audience, role_ids, f"{label}.audience")
    _known_roles(step.targets, role_ids, f"{label}.targets")
    if step.speaker and step.speaker not in role_ids:
        raise ValueError(f"{label}.speaker 不存在: {step.speaker!r}")
    _known_ids(step.reveals, fact_ids, f"{label}.reveals")


def _validate_scene_end(
    scene: SceneSpec, role_ids: set[str], fact_ids: set[str]
) -> None:
    """校验结束时刻的位置与自动结束条件的引用。

    结束时刻必须是最后一个回合的最后一个节拍；它结束场景，因此后面
    不能再有不可达的内容。自动条件只引用已知事实与角色。
    """
    end_positions: list[tuple[int, int]] = []
    for round_index, round_item in enumerate(scene.rounds):
        for beat_index, beat in enumerate(round_item.beats):
            if beat.verb == "end":
                end_positions.append((round_index, beat_index))
    if len(end_positions) > 1:
        raise ValueError(
            f"场景 {scene.id} 只能有一个结束时刻"
        )
    if end_positions:
        round_index, beat_index = end_positions[0]
        last_round = len(scene.rounds) - 1
        last_beat = len(scene.rounds[last_round].beats) - 1
        if round_index != last_round or beat_index != last_beat:
            raise ValueError(
                f"场景 {scene.id} 的结束时刻必须是最后一个回合的最后一个节拍"
            )
    seen: set[tuple[str, str]] = set()
    for condition in scene.end_when:
        if condition.fact_id not in fact_ids:
            raise ValueError(
                f"场景 {scene.id}.end_when 引用了未知事实: "
                f"{condition.fact_id}"
            )
        if condition.role_id and condition.role_id not in role_ids:
            raise ValueError(
                f"场景 {scene.id}.end_when 引用了未知角色: "
                f"{condition.role_id}"
            )
        key = (condition.fact_id, condition.role_id)
        if key in seen:
            raise ValueError(
                f"场景 {scene.id}.end_when 存在重复条件: "
                f"{condition.fact_id}"
            )
        seen.add(key)


def _event_dict(event: EventSpec) -> dict[str, Any]:
    """导出环境事件定义。"""
    return {
        "id": event.id,
        "name": event.name,
        "kind": event.kind,
        "text": event.text,
        "description": event.description,
        "data": copy.deepcopy(event.data),
        "audience": list(event.audience),
        "reply_audience": list(event.reply_audience),
        "activation": event.activation.value,
        "message_role": event.message_role,
        "source_id": event.source_id,
        "whisper": event.whisper,
        "max_depth": event.max_depth,
        "speech_activation": event.speech_activation.value,
        "interrupt": event.interrupt,
        "patch": copy.deepcopy(event.patch),
        "reveals": list(event.reveals),
        "tags": list(event.tags),
    }


def _step_dict(step: ScriptStep) -> dict[str, Any]:
    """导出对话步骤、环境节拍或结束时刻。"""
    if step.verb == "end":
        return {"verb": "end", "note": step.note}
    if step.verb == "environment":
        return {
            "verb": "environment",
            "event_id": step.event_id,
            "note": step.note,
        }
    return {
        "verb": step.verb,
        "target": step.target,
        "text": step.text,
        "speaker": step.speaker,
        "targets": list(step.targets),
        "audience": list(step.audience),
        "note": step.note,
        "message_role": step.message_role,
        "source_id": step.source_id,
        "activation": step.activation.value,
        "interrupt": step.interrupt,
        "whisper": step.whisper,
        "max_depth": step.max_depth,
        "speech_activation": step.speech_activation.value,
        "reveals": list(step.reveals),
    }


def _optional_non_negative_int(value: Any, label: str) -> int | None:
    """解析可空非负整数。"""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{label} 必须是非负整数")
    return value


def _safe_id(value: str, label: str) -> None:
    """拒绝会破坏文件映射或界面选择的值。"""
    if not value or any(char in value for char in "/\\"):
        raise ValueError(f"{label} 必须是非空且不含路径分隔符的字符串")


def _unique_ids(items: tuple[Any, ...], label: str) -> None:
    """检查同一集合内 id 唯一。"""
    seen: set[str] = set()
    for item in items:
        if item.id in seen:
            raise ValueError(f"重复的 {label} id: {item.id}")
        seen.add(item.id)


def _known_roles(values: Iterable[str], role_ids: set[str], label: str) -> None:
    """检查角色引用存在。"""
    for value in values:
        if value not in role_ids:
            raise ValueError(f"{label} 引用了未知角色: {value}")


def _known_ids(values: Iterable[str], known: set[str], label: str) -> None:
    """检查事实引用存在。"""
    for value in values:
        if value not in known:
            raise ValueError(f"{label} 引用了未知事实: {value}")
