"""角色响应契约：LLM 输出信封的解析与校验。

LLM 只能产出这个中性信封，不能直接驱动游戏：
- say：角色本回合说的话，null 表示沉默；
- actions：白名单内的游戏动作；
- effects：可选的会话层内部效果，是否允许由 influence 插件的权限决定。

解析是 fail-closed 的：任何格式错误、未知动作或未知效果都会抛
ResponseParseError，由 agent 循环统一降级到角色预制台词。
"""

import json
from collections.abc import Iterable
from dataclasses import dataclass, field

from npc_agent.shared.actions import Action, ActionRegistry, default_action_registry
from npc_agent.shared.internal_effect import InternalEffect
from npc_agent.shared.tool_contracts import ToolCall


@dataclass
class RoleResponse:
    """一个角色回合的语义结果，供历史、输出层和内部效果共同使用。

    tool_calls 是中间态：agent 循环执行后会把结果回填给模型再请求一次；
    最终响应里的 tool_calls 应为空。
    """

    say: str | None
    actions: list[Action]
    effects: list[InternalEffect] = field(default_factory=list)
    tool_calls: list[ToolCall] = field(default_factory=list)


class ResponseParseError(ValueError):
    """LLM 输出不是合法信封或含未知项；调用方应降级到预制台词。"""


def schema_hint(
    effect_kinds: Iterable[str] | None = None,
    action_registry: ActionRegistry | None = None,
) -> str:
    """从动作/效果注册表生成提示词说明，避免提示词与解析器漂移。"""
    registry = action_registry or default_action_registry()
    examples = []
    for name, cls in registry.items():
        fields = ", ".join(f'"{f}": "..."' for f in cls.__dataclass_fields__)
        examples.append(f'{{"type": "{name}", {fields}}}')
    kinds = "|".join(effect_kinds or ())
    if kinds:
        effects = (
            f'[{{"kind": "{kinds}", "target": "<role_id>", '
            '"text": "...", "reason": "...", '
            '"data": {"<效果专属参数>": "..."}}]'
        )
    else:
        effects = "[]"
    tools = '[{"name": "...", "arguments": {...}}]'
    return (
        '{"say": "...", "actions": ['
        + ", ".join(examples)
        + '], "effects": '
        + effects
        + ', "tools": '
        + tools
        + "}"
    )


def strip_code_fence(raw: str) -> str:
    """剥掉 markdown 代码围栏（本地小模型常把 JSON 包在 ```json ... ``` 里）。

    这是核心默认清洗，开箱即用；before_parse 钩子仍可在其上做额外转换。
    解析器本体保持 fail-closed，不容忍其它脏格式。
    """
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1]
        if text.rstrip().endswith("```"):
            text = text.rstrip()[:-3]
    return text.strip()


def parse_response(
    raw: str,
    effect_kinds: Iterable[str] | None = None,
    action_registry: ActionRegistry | None = None,
) -> RoleResponse:
    """解析 LLM 原始输出；任何不合法内容都抛 ResponseParseError。"""
    allowed_effects = set(effect_kinds or ())
    registry = action_registry or default_action_registry()
    try:
        data = json.loads(strip_code_fence(raw))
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
        if not isinstance(item, dict) or item.get("type") not in registry:
            raise ResponseParseError(f"未知动作: {item!r}")
        fields = {k: v for k, v in item.items() if k != "type"}
        if not all(isinstance(v, str) for v in fields.values()):
            raise ResponseParseError(f"动作字段必须是字符串: {item!r}")
        try:
            actions.append(registry.get(item["type"])(**fields))
        except TypeError as e:
            raise ResponseParseError(f"动作字段不匹配: {item!r}") from e

    raw_effects = data.get("effects") or []
    if not isinstance(raw_effects, list):
        raise ResponseParseError("effects 必须是数组")
    effects: list[InternalEffect] = []
    for item in raw_effects:
        if not isinstance(item, dict) or item.get("kind") not in allowed_effects:
            raise ResponseParseError(f"未知内部效果: {item!r}")
        target = item.get("target", item.get("target_id"))
        text = item.get("text", "")
        reason = item.get("reason", "")
        if not isinstance(target, str) or not target:
            raise ResponseParseError(f"效果 target 必须是非空字符串: {item!r}")
        if not isinstance(text, str) or not isinstance(reason, str):
            raise ResponseParseError(f"效果 text/reason 必须是字符串: {item!r}")
        known = {"kind", "target", "target_id", "text", "reason", "data"}
        data = {k: v for k, v in item.items() if k not in known}
        explicit = item.get("data")
        if isinstance(explicit, dict):
            data = {**explicit, **data}
        effects.append(
            InternalEffect(
                source_id="",
                target_id=target,
                kind=item["kind"],
                text=text,
                reason=reason,
                data=data,
            )
        )

    raw_tools = data.get("tools") or []
    if not isinstance(raw_tools, list):
        raise ResponseParseError("tools 必须是数组")
    tool_calls: list[ToolCall] = []
    for index, item in enumerate(raw_tools):
        if not isinstance(item, dict):
            raise ResponseParseError(f"工具调用必须是对象: {item!r}")
        name = item.get("name")
        arguments = item.get("arguments") or {}
        if not isinstance(name, str) or not name:
            raise ResponseParseError(f"工具名必须是非空字符串: {item!r}")
        if not isinstance(arguments, dict):
            raise ResponseParseError(f"工具参数必须是对象: {item!r}")
        tool_calls.append(
            ToolCall(
                call_id=str(item.get("call_id") or f"tool:{index}"),
                name=name,
                arguments=arguments,
            )
        )
    return RoleResponse(
        say=say, actions=actions, effects=effects, tool_calls=tool_calls
    )
