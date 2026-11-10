"""出站中性动作 + LLM 输出解析（会话层→输出层的交流契约）。

LLM 输出 JSON 信封：{"say": "...", "actions": [{"type": "emote", "name": "nod"}, ...]}
动作保持在语义层（"走到玩家面前"），寻路/动画等引擎细节由输出层负责。
动作白名单 LLM_ACTION_TYPES 是唯一事实源：提示词里的格式说明由它生成。
"""

import json
from dataclasses import dataclass


@dataclass(frozen=True)
class Say:
    text: str


@dataclass(frozen=True)
class Emote:
    name: str


@dataclass(frozen=True)
class MoveTo:
    target: str


Action = Say | Emote | MoveTo

# LLM 可输出的动作白名单（Say 来自信封的 say 字段，不在此列）
LLM_ACTION_TYPES: dict[str, type] = {"emote": Emote, "move_to": MoveTo}


class ResponseParseError(ValueError):
    """LLM 输出不是合法信封或含未知动作 -> fail-closed，走降级台词。"""


@dataclass
class NpcResponse:
    say: str | None
    actions: list[Action]


def schema_hint() -> str:
    """从白名单生成提示词里的输出格式说明，保证两者永不漂移。"""
    examples = []
    for name, cls in LLM_ACTION_TYPES.items():
        fields = ", ".join(f'"{f}": "..."' for f in cls.__dataclass_fields__)
        examples.append(f'{{"type": "{name}", {fields}}}')
    return '{"say": "...", "actions": [' + ", ".join(examples) + "]}"


def parse_response(raw: str) -> NpcResponse:
    """解析 LLM 原始输出。任何不合法（含未知动作类型）都抛 ResponseParseError。"""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ResponseParseError(f"输出不是 JSON: {e}") from e
    if not isinstance(data, dict):
        raise ResponseParseError("输出顶层必须是 JSON 对象")

    say = data.get("say")
    if say is not None and not isinstance(say, str):
        raise ResponseParseError("say 必须是字符串")

    raw_actions = data.get("actions") or []
    if not isinstance(raw_actions, list):
        raise ResponseParseError("actions 必须是数组")

    actions: list[Action] = []
    for item in raw_actions:
        if not isinstance(item, dict) or item.get("type") not in LLM_ACTION_TYPES:
            raise ResponseParseError(f"未知动作: {item!r}")
        fields = {k: v for k, v in item.items() if k != "type"}
        if not all(isinstance(v, str) for v in fields.values()):
            raise ResponseParseError(f"动作字段必须是字符串: {item!r}")
        try:
            actions.append(LLM_ACTION_TYPES[item["type"]](**fields))
        except TypeError as e:
            raise ResponseParseError(f"动作字段不匹配: {item!r}") from e
    return NpcResponse(say=say, actions=actions)