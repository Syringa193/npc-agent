"""Studio 外显边界脱敏：按敏感字段名与已学到的秘密值递归替换。

Redactor 不修改输入，也不进入权威记录流；它只用于 Studio 的事件、快照等
外显边界。字段名命中敏感集合时整字段替换；已知秘密值出现在文本中时替换为
统一标记。未知对象原样保留。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

REDACTED = "[redacted]"
DEFAULT_SENSITIVE_FIELDS = frozenset(
    {
        "api_key",
        "apikey",
        "authorization",
        "password",
        "refresh_token",
        "secret",
        "secrets",
        "token",
        "access_token",
    }
)


class Redactor:
    """维护一组敏感字段与秘密值，并生成不共享引用的脱敏副本。

    投影只认识 Mapping/Sequence/str；dataclass 等未知对象原样返回（既不脱敏
    也不复制），调用方必须先用 to_jsonable 等工具转成纯数据结构再传入。
    """

    def __init__(
        self,
        *,
        fields: frozenset[str] | set[str] | None = None,
        marker: str = REDACTED,
        min_secret_length: int = 3,
    ) -> None:
        """保存字段名集合、替换标记与已学到的秘密值。

        过短的敏感值（例如 "1"）不参与全文替换，避免误伤所有 UI 文本；
        敏感字段本身仍会整字段脱敏。
        """
        self._fields = frozenset(
            str(field).lower()
            for field in (fields if fields is not None else DEFAULT_SENSITIVE_FIELDS)
        )
        self._marker = marker
        self._min_secret_length = max(0, int(min_secret_length))
        self._secrets: set[str] = set()
        self._ordered: tuple[str, ...] = ()

    def learn(self, value: Any) -> None:
        """从任意结构中收集敏感字段下的字符串值，供后续投影使用。"""
        self._collect(value)

    def redact(self, value: Any) -> Any:
        """返回脱敏后的独立副本；先学习输入中的秘密值再替换。"""
        self.learn(value)
        return self._project(value)

    def _collect(self, value: Any) -> None:
        """递归收集敏感字段下的字符串值。"""
        if isinstance(value, Mapping):
            for key, item in value.items():
                if self._is_sensitive(key):
                    self._collect_strings(item)
                else:
                    self._collect(item)
        elif isinstance(value, Sequence) and not isinstance(
            value, (str, bytes, bytearray)
        ):
            for item in value:
                self._collect(item)

    def _collect_strings(self, value: Any) -> None:
        """递归收集一个敏感字段值中的非短字符串。"""
        if isinstance(value, str):
            if (
                len(value) >= self._min_secret_length
                and value not in self._secrets
            ):
                self._secrets.add(value)
                self._ordered = ()
        elif isinstance(value, Mapping):
            for item in value.values():
                self._collect_strings(item)
        elif isinstance(value, Sequence) and not isinstance(
            value, (str, bytes, bytearray)
        ):
            for item in value:
                self._collect_strings(item)

    def _project(self, value: Any) -> Any:
        """递归构造脱敏副本，不修改原容器。"""
        if isinstance(value, Mapping):
            return {
                key: self._marker
                if self._is_sensitive(key)
                else self._project(item)
                for key, item in value.items()
            }
        if isinstance(value, Sequence) and not isinstance(
            value, (str, bytes, bytearray)
        ):
            return [self._project(item) for item in value]
        if isinstance(value, str):
            return self._redact_text(value)
        return value

    def _redact_text(self, text: str) -> str:
        """按长度倒序替换文本中的已知秘密值；排序结果在新秘密加入时才重建。"""
        if not self._ordered:
            self._ordered = tuple(
                sorted(self._secrets, key=len, reverse=True)
            )
        for secret in self._ordered:
            if secret in text:
                text = text.replace(secret, self._marker)
        return text

    def _is_sensitive(self, key: Any) -> bool:
        """判断字段名是否命中敏感集合。"""
        return str(key).lower() in self._fields


__all__ = ["DEFAULT_SENSITIVE_FIELDS", "REDACTED", "Redactor"]
