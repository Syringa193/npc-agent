"""Studio 的声明式项目合同：角色、通道、事实、场景与回放脚本。"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from conversation.role.types import RoleCard
from conversation.types import Activation

PROFILE_NAMES = ("speech", "reactive", "causal", "full")
PROJECT_MODES = ("game", "narrative")
SCRIPT_VERBS = ("receive", "announce", "tell", "notify", "ask", "speak", "say")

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
class SceneSpec:
    """一个可手动触发的场景或叙事节拍。"""

    id: str
    name: str
    description: str = ""
    participants: tuple[str, ...] = ()
    event: dict[str, Any] = field(default_factory=dict)
    reveals: tuple[str, ...] = ()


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
    max_depth: int | None = None
    speech_activation: Activation = Activation.AUTO
    reveals: tuple[str, ...] = ()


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
    facts: tuple[FactSpec, ...] = ()
    scenes: tuple[SceneSpec, ...] = ()
    script: tuple[ScriptStep, ...] = ()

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
        if not role_ids:
            raise ValueError("项目至少需要一个角色")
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
        facts = tuple(_fact(item) for item in _list(root.get("facts", []), "facts"))
        _unique_ids(facts, "fact")
        fact_ids = {fact.id for fact in facts}
        for fact in facts:
            _known_roles(fact.known_by, role_ids, f"fact {fact.id}.known_by")
            _known_roles(fact.reveal_to, role_ids, f"fact {fact.id}.reveal_to")
        scenes = tuple(
            _scene(item) for item in _list(root.get("scenes", []), "scenes")
        )
        _unique_ids(scenes, "scene")
        for scene in scenes:
            _known_roles(scene.participants, role_ids, f"scene {scene.id}.participants")
            _known_ids(scene.reveals, fact_ids, f"scene {scene.id}.reveals")
            if "audience" in scene.event:
                _known_roles(
                    _text_tuple(
                        scene.event["audience"],
                        f"scene {scene.id}.event.audience",
                    ),
                    role_ids,
                    f"scene {scene.id}.event.audience",
                )
        script = tuple(
            parse_script_step(item)
            for item in _list(root.get("script", []), "script")
        )
        for step in script:
            if step.target not in {"all", *role_ids}:
                raise ValueError(f"脚本目标 {step.target!r} 不存在")
            if step.verb in {"tell", "notify", "ask", "speak"} and step.target == "all":
                raise ValueError(f"脚本动词 {step.verb} 需要具体的目标角色")
            _known_roles(step.audience, role_ids, "script.audience")
            _known_roles(step.targets, role_ids, "script.targets")
            if step.speaker and step.speaker not in role_ids:
                raise ValueError(f"脚本说话者 {step.speaker!r} 不存在")
            _known_ids(step.reveals, fact_ids, "script.reveals")
        if profile == "speech" and any(step.verb == "say" for step in script):
            raise ValueError("speech 模板未安装传播组件，script 不能使用 say")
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
            facts=facts,
            scenes=scenes,
            script=script,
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
            "scenes": [
                {
                    "id": scene.id,
                    "name": scene.name,
                    "description": scene.description,
                    "participants": list(scene.participants),
                    "event": copy.deepcopy(scene.event),
                    "reveals": list(scene.reveals),
                }
                for scene in self.scenes
            ],
            "script": [
                {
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
                for step in self.script
            ],
        }

    def role_map(self) -> dict[str, RoleSpec]:
        """返回角色 id 到定义的索引。"""
        return {role.id: role for role in self.roles}

    def scene_map(self) -> dict[str, SceneSpec]:
        """返回场景 id 到定义的索引。"""
        return {scene.id: scene for scene in self.scenes}

    def fact_map(self) -> dict[str, FactSpec]:
        """返回事实 id 到定义的索引。"""
        return {fact.id: fact for fact in self.facts}


def load_project(path: str | Path) -> StudioProject:
    """从项目文件或包含 project.json 的目录加载项目。"""
    import json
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
    return StudioProject.from_dict(data)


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


def _scene(value: Any) -> SceneSpec:
    """解析单个场景。"""
    data = _dict(value, "scene")
    scene_id = _text(data.get("id"), "scene.id")
    _safe_id(scene_id, "scene.id")
    name = _text(data.get("name", scene_id), f"scene {scene_id}.name")
    event = _dict(data.get("event", {}), f"scene {scene_id}.event")
    if "message_role" in event:
        message_role = _text(
            event["message_role"], f"scene {scene_id}.event.message_role"
        )
        if message_role not in {"user", "system"}:
            raise ValueError(
                f"scene {scene_id}.event.message_role 必须是 user 或 system"
            )
    if "source_id" in event:
        source_id = _text(
            event["source_id"], f"scene {scene_id}.event.source_id"
        )
        if not source_id:
            raise ValueError(
                f"scene {scene_id}.event.source_id 不能为空"
            )
    activation = (
        parse_activation(
            event["activation"], f"scene {scene_id}.event.activation"
        )
        if "activation" in event
        else Activation.AUTO
    )
    scene_audience = None
    if "audience" in event:
        scene_audience = _text_tuple(
            event["audience"], f"scene {scene_id}.event.audience"
        )
    if "whisper" in event:
        whisper = _flag(event["whisper"], f"scene {scene_id}.event.whisper")
        if whisper and not scene_audience:
            raise ValueError(
                f"scene {scene_id}.event.whisper 需要同时指定 audience"
            )
    if "interrupt" in event:
        interrupt = _flag(
            event["interrupt"], f"scene {scene_id}.event.interrupt"
        )
        if interrupt and activation is not Activation.FORCE:
            raise ValueError(
                f"scene {scene_id}.event.interrupt 仅允许与 activation=force 搭配"
            )
    if "max_depth" in event:
        max_depth = event["max_depth"]
        if (
            isinstance(max_depth, bool)
            or not isinstance(max_depth, int)
            or max_depth < 0
        ):
            raise ValueError(
                f"scene {scene_id}.event.max_depth 必须是非负整数"
            )
    if "speech_activation" in event:
        parse_activation(
            event["speech_activation"],
            f"scene {scene_id}.event.speech_activation",
        )
    return SceneSpec(
        id=scene_id,
        name=name,
        description=_text(
            data.get("description", ""), f"scene {scene_id}.description"
        ),
        participants=_text_tuple(
            data.get("participants", []), f"scene {scene_id}.participants"
        ),
        event=event,
        reveals=_text_tuple(data.get("reveals", []), f"scene {scene_id}.reveals"),
    )


def parse_script_step(value: Any) -> ScriptStep:
    """解析一条剧情步骤，并在加载期拒绝动词语义不支持的参数。"""
    data = _dict(value, "script step")
    if "verb" not in data:
        raise ValueError("script.verb 不能为空")
    verb = _text(data["verb"], "script.verb")
    if verb not in SCRIPT_VERBS:
        raise ValueError(f"未知脚本动词: {verb}")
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
    max_depth = data.get("max_depth")
    if max_depth is not None and (
        isinstance(max_depth, bool)
        or not isinstance(max_depth, int)
        or max_depth < 0
    ):
        raise ValueError("script.max_depth 必须是非负整数")
    speech_activation = parse_activation(
        data.get("speech_activation", "auto"), "script.speech_activation"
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


def _known_roles(values: tuple[str, ...], role_ids: set[str], label: str) -> None:
    """检查角色引用存在。"""
    for value in values:
        if value not in role_ids:
            raise ValueError(f"{label} 引用了未知角色: {value}")


def _known_ids(values: tuple[str, ...], known: set[str], label: str) -> None:
    """检查事实引用存在。"""
    for value in values:
        if value not in known:
            raise ValueError(f"{label} 引用了未知事实: {value}")
