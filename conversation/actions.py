"""出站中性动作：角色响应经过解析后，输出层按游戏注册的类型解释。

动作形状由 ActionCodec 完全拥有：解析、校验与 schema 都在装配方注册项中。
核心只提供文本通道 Say、codec 合同与注册表，不替具体动作猜字段类型。
Say 来自响应的 say 字段，不经过动作注册表。Emote/MoveTo 是随框架提供的
默认动作内容，由默认栈通过 install_actions 注册；游戏可以换成自己的动作类型。
"""

from __future__ import annotations

import types
from collections.abc import Callable, ItemsView
from dataclasses import MISSING, dataclass, fields
from typing import Any, Protocol, Union, get_args, get_origin, get_type_hints


@dataclass(frozen=True)
class Say:
    """角色说出的一段话；输出层保证文本先于其他动作交付。"""

    text: str


Action = Any


class ActionCodec(Protocol):
    """动作注册项：负责模型数据到动作对象的转换与 schema。"""

    def parse(self, data: dict[str, Any]) -> Action:
        """解析并校验动作字段。"""
        ...

    def schema(self) -> dict[str, Any]:
        """返回动作字段的 JSON schema。"""
        ...


def _annotation_schema(annotation: Any) -> dict[str, Any]:
    """把常见 Python 类型注解映射为 JSON schema 片段。"""
    if annotation is str:
        return {"type": "string"}
    if annotation is bool:
        return {"type": "boolean"}
    if annotation is int:
        return {"type": "integer"}
    if annotation is float:
        return {"type": "number"}
    if annotation is dict:
        return {"type": "object"}
    if annotation in (list, tuple, set):
        return {"type": "array"}
    origin = get_origin(annotation)
    args = get_args(annotation)
    if origin in (Union, types.UnionType):
        return {"anyOf": [_annotation_schema(arg) for arg in args]}
    if origin is dict:
        return {"type": "object"}
    if origin in (list, tuple, set):
        item_schema = _annotation_schema(args[0]) if args else {}
        return {"type": "array", "items": item_schema}
    return {}


@dataclass(frozen=True)
class DataclassActionCodec:
    """数据类动作的默认 codec；字段类型由数据类注解决定。"""

    action_cls: type

    def parse(self, data: dict[str, Any]) -> Action:
        """用数据类构造函数解析动作字段。"""
        if not isinstance(data, dict):
            raise TypeError("动作字段必须是对象")
        return self.action_cls(**data)

    def schema(self) -> dict[str, Any]:
        """从数据类字段生成对象 schema。"""
        action_fields = fields(self.action_cls)
        hints = get_type_hints(self.action_cls)
        return {
            "type": "object",
            "properties": {
                field.name: _annotation_schema(hints.get(field.name, field.type))
                for field in action_fields
            },
            "required": [
                field.name
                for field in action_fields
                if field.default is MISSING
                and field.default_factory is MISSING
            ],
        }


class ActionRegistry:
    """可注册动作 codec 的表：解析器、提示词与插件共用。"""

    def __init__(self, codecs: dict[str, ActionCodec] | None = None) -> None:
        """从给定 codec 表初始化；未传时为空表。"""
        self._codecs: dict[str, ActionCodec] = dict(codecs or {})

    def register(
        self, name: str, codec: ActionCodec
    ) -> Callable[[], None]:
        """注册动作 codec，返回撤销函数。"""
        previous = self._codecs.get(name)
        self._codecs[name] = codec

        def remove() -> None:
            """撤销本次注册并恢复旧 codec。"""
            if self._codecs.get(name) is codec:
                if previous is None:
                    self._codecs.pop(name, None)
                else:
                    self._codecs[name] = previous

        return remove

    def parse(self, item: dict[str, Any]) -> Action:
        """按注册 codec 解析一条模型动作规格。"""
        if not isinstance(item, dict):
            raise TypeError("动作规格必须是对象")
        name = item.get("type")
        if not isinstance(name, str) or name not in self._codecs:
            raise ValueError(f"未知动作: {item!r}")
        fields = {key: value for key, value in item.items() if key != "type"}
        return self._codecs[name].parse(fields)

    def __contains__(self, name: object) -> bool:
        """判断动作名是否已注册。"""
        return name in self._codecs

    def get(self, name: str) -> ActionCodec | None:
        """按名称取动作 codec。"""
        return self._codecs.get(name)

    def items(self) -> ItemsView[str, ActionCodec]:
        """返回名称到 codec 的可迭代视图。"""
        return self._codecs.items()

    def names(self) -> tuple[str, ...]:
        """返回排序后的已注册动作名。"""
        return tuple(sorted(self._codecs))

    def schemas(self) -> dict[str, dict[str, Any]]:
        """返回全部动作的 JSON schema。"""
        return {
            name: codec.schema() for name, codec in self._codecs.items()
        }


def default_action_registry() -> ActionRegistry:
    """核心默认空注册表；具体动作由装配方按需注册。"""
    return ActionRegistry()


# -- 默认动作内容 ----------------------------------------------------------


@dataclass(frozen=True)
class Emote:
    """一个具名表情/动作。"""

    name: str


@dataclass(frozen=True)
class MoveTo:
    """移动到某个目标对象附近。"""

    target: str


def install_actions(api: Any) -> None:
    """注册默认动作类型 emote / move_to。"""
    api.register_action("emote", DataclassActionCodec(Emote))
    api.register_action("move_to", DataclassActionCodec(MoveTo))
