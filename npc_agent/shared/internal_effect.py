"""会话层内部效果契约：角色之间互相影响，但不产生游戏输出。

这是中性信封：核心只负责把效果作为定向消息投递，kind 的语义完全由插件
注册的效果处理器解释。核心不内置任何效果类型，也不解释专属参数——
新效果类型的额外字段放 data，由目标角色的效果插件提取处理。
"""

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class InternalEffect:
    source_id: str
    target_id: str
    kind: str          # 开放注册：cancel 由参考插件提供，其余由开发者注册
    text: str = ""
    reason: str = ""
    # 开放参数（kwargs 风格）：效果专属字段放这里，核心不解释、不写死。
    data: dict[str, Any] = field(default_factory=dict)