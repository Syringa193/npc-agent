"""提议工具：参数校验后写入回合缓冲，本身不修改角色或游戏状态。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from conversation.role.types import RolePatch, RoleUpdate, ToolCall, ToolResult

from .buffer import ProposalBuffer

ProposalBuilder = Callable[[dict[str, Any], str], RolePatch]


@dataclass(frozen=True)
class ProposalTool:
    """一个只读工具定义与其对应的 RolePatch 构造器。"""

    name: str
    description: str
    schema: dict[str, Any]
    build: ProposalBuilder

    def install(self, api: Any, buffer: ProposalBuffer) -> None:
        """注册工具；执行时只向本回合缓冲追加提议。"""

        def handler(call: ToolCall, role_id: str) -> ToolResult:
            """执行提议工具并把结果写入缓冲。"""
            return self.execute(call, role_id, buffer)

        api.register_tool(
            self.name,
            handler,
            description=self.description,
            schema=self.schema,
        )

    def execute(
        self, call: ToolCall, role_id: str, buffer: ProposalBuffer
    ) -> ToolResult:
        """构造并缓存一个提议；提交仍由最终响应统一完成。"""
        try:
            patch = self.build(dict(call.arguments), role_id)
            buffer.append(role_id, patch)
        except (TypeError, ValueError, KeyError) as exc:
            return ToolResult(
                call.call_id, False, error=f"proposal_error: {exc}"
            )
        return ToolResult(
            call.call_id,
            True,
            content={
                "proposed": True,
                "updates": len(patch.updates),
            },
        )


def make_role_update_tool() -> ProposalTool:
    """返回默认的 propose_role_update 工具定义。

    只允许 card/configs 两类字段；RoleCard/Role 的既有校验仍在提交时执行。
    """
    schema = {
        "type": "object",
        "properties": {
            "field": {
                "type": "string",
                "enum": ["card", "configs"],
            },
            "value": {"type": "object"},
        },
        "required": ["field", "value"],
        "additionalProperties": False,
    }

    def build(arguments: dict[str, Any], role_id: str) -> RolePatch:
        """把工具参数转换为字段级 RolePatch。"""
        field = arguments.get("field")
        value = arguments.get("value")
        if field not in {"card", "configs"}:
            raise ValueError("field 必须是 card 或 configs")
        if not isinstance(value, dict):
            raise ValueError("value 必须是对象")
        return RolePatch(updates=(RoleUpdate(field, value),))

    return ProposalTool(
        name="propose_role_update",
        description=(
            "提议修改本角色的卡或配置；提议会在本回合最终响应提交时统一校验，"
            "工具本身不立即写入。"
        ),
        schema=schema,
        build=build,
    )


__all__ = ["ProposalBuilder", "ProposalTool", "make_role_update_tool"]
