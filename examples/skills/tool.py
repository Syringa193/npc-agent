"""只读技能工具：模型通过 read_skill 请求正文，正文在下一轮上下文中注入。"""

from __future__ import annotations

from typing import Any

from conversation.role.types import ToolCall, ToolResult

from .runtime import READ_SKILL_TOOL, SkillRuntime

_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "minLength": 1},
    },
    "required": ["name"],
    "additionalProperties": False,
}


class ReadSkillTool:
    """把技能激活包装为只读工具；不返回正文，避免与上下文块重复。"""

    def __init__(self, runtime: SkillRuntime) -> None:
        """绑定技能运行时。"""
        self._runtime = runtime

    def install(self, api: Any) -> None:
        """向插件 API 注册 read_skill 工具。"""
        api.register_tool(
            READ_SKILL_TOOL,
            self.execute,
            description=(
                "加载一个可用技能的完整说明；正文会在下一次模型请求中提供。"
            ),
            schema=_SCHEMA,
        )

    def execute(self, call: ToolCall, role_id: str) -> ToolResult:
        """激活技能并返回简短确认；失败不改变激活状态。"""
        name = call.arguments.get("name")
        if not isinstance(name, str) or not name.strip():
            return ToolResult(
                call.call_id,
                False,
                error="invalid_arguments: name 必须是非空字符串",
            )
        try:
            activation = self._runtime.activate(role_id, name.strip())
        except ValueError as exc:
            return ToolResult(call.call_id, False, error=f"skill_error: {exc}")
        except OSError as exc:
            return ToolResult(call.call_id, False, error=f"skill_io_error: {exc}")
        return ToolResult(
            call.call_id,
            True,
            content={
                "loaded": activation.meta.name,
                "already_active": activation.already_active,
            },
        )


__all__ = ["ReadSkillTool"]
