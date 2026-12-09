"""激活安装入口：设置角色默认策略或调用方注入的策略。

安装函数只做接线；策略选择由调用方负责。传入的 strategy 可以是固定规则，
也可以是 threshold_activation(...) 构造的阈值策略。默认策略绑定到所有未覆盖
角色；角色级覆盖由 PluginAPI.set_role_activation_strategy 设置。默认策略的
冷却状态在安装时创建，并通过 RolePatchCommitted / RoleClosed 维护。
"""

from __future__ import annotations

from conversation.plugins.api import PluginAPI
from conversation.turn_events import RolePatchCommitted, RoleClosed
from conversation.types import ActivationStrategy

from .ambient import _ActivationTracker, ambient_activation


def install_activation(
    api: PluginAPI,
    strategy: ActivationStrategy | None = None,
) -> None:
    """安装激活默认策略；不传 strategy 时使用默认环境策略。"""
    if strategy is not None:
        api.set_default_activation_strategy(strategy)
        return
    tracker = _ActivationTracker()

    def remember(event: RolePatchCommitted) -> None:
        """记录提交时间，作为冷却依据。"""
        tracker.mark(event.role_id)

    def forget(event: RoleClosed) -> None:
        """角色关闭后清理冷却状态。"""
        tracker.forget(event.role_id)

    api.on_event(RolePatchCommitted, remember)
    api.on_event(RoleClosed, forget)
    api.set_default_activation_strategy(ambient_activation(tracker))


__all__ = ["install_activation"]
