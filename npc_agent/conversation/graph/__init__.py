"""graph：静态关系图与消息信封。

- topology：角色成员、边、邻接查询（无时间/状态/插件）；
- edges：Edge / EdgeSet；
- messages：GraphMessage + Speech/Effect/Perceived 正文。

角色运行时的动态状态在 runtime/role_state；投递、插件、传播都在 runtime。
"""

from .edges import Edge, EdgeSet
from .messages import (
    EffectMessage,
    GraphMessage,
    PerceivedMessage,
    SpeechMessage,
)
from .topology import GraphTopology

__all__ = [
    "Edge",
    "EdgeSet",
    "EffectMessage",
    "GraphMessage",
    "GraphTopology",
    "PerceivedMessage",
    "SpeechMessage",
]
