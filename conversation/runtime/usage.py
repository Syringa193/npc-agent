"""用量计费端口：宿主注入价格表，runtime 只保存归一化结果。

价格表、币种和模型窗口都属于宿主配置；runtime 不内置任何模型价格。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol


class UsagePricer(Protocol):
    """把一次模型用量的原始字段换算为成本。"""

    def __call__(
        self, model: str, usage: Mapping[str, Any]
    ) -> float:
        """返回该次请求的成本；未知模型应返回 0 或宿主默认值。"""
        ...


__all__ = ["UsagePricer"]
