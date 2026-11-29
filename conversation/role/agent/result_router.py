"""Role 层默认结果路由：准备本地历史补丁与 Runtime 外部命令。

默认只做显式语义路由，不猜测、不自动改角色卡：非空 say 形成 dialogue
历史并交给 Runtime 输出；actions/effects 规格原样上交；开放字段进入
RuntimeCommands.data，由 Runtime 决定如何使用。
"""

from __future__ import annotations

from conversation.role.types import (
    HistoryEntry,
    ModelResponse,
    ResultRouteContext,
    RolePatch,
    RuntimeCommands,
    TurnProduct,
)


class DefaultResultRouter:
    """框架默认结果路由：say→RolePatch.history + Runtime 输出。"""

    def route(
        self, context: ResultRouteContext, response: ModelResponse
    ) -> TurnProduct:
        """把模型中间响应路由为 RolePatch 与 RuntimeCommands。"""
        history: tuple[HistoryEntry, ...] = ()
        if response.say:
            history = (
                HistoryEntry(
                    "dialogue",
                    {"text": response.say},
                    source_id=context.role_id,
                    turn_id=context.token.turn_id,
                ),
            )
        return TurnProduct(
            role_patch=RolePatch(
                history=history,
                updates=tuple(response.role_updates),
            ),
            runtime=RuntimeCommands(
                say=response.say,
                actions=tuple(response.actions),
                effects=tuple(response.effects),
                data=dict(response.data),
            ),
        )


__all__ = ["DefaultResultRouter"]
