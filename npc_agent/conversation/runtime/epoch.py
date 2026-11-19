"""runtime 的逻辑时间：epoch 表示一次外部输入/波次，activation 表示角色版本。

图不存时间；消息信封携带 epoch，回合令牌携带 activation。
全局 epoch 只用于排序与观测，不能用它淘汰其他角色的在途回合。
"""

from __future__ import annotations

import itertools


class EpochClock:
    def __init__(self) -> None:
        self._epochs = itertools.count(1)
        self._activations: dict[str, int] = {}
        self._current = 0

    @property
    def current(self) -> int:
        return self._current

    def next_epoch(self) -> int:
        self._current = next(self._epochs)
        return self._current

    def next_activation(self, role_id: str) -> int:
        value = self._activations.get(role_id, 0) + 1
        self._activations[role_id] = value
        return value

    def activation(self, role_id: str) -> int:
        return self._activations.get(role_id, 0)

    def snapshot(self) -> dict:
        return {
            "epoch": self._current,
            "activations": dict(self._activations),
        }