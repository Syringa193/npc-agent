"""示例扩展：角色一致性守卫（拦截越狱/破格输出）。

PLUGIN_KIND = "role"：这是第三层角色内部钩子插件，用 after_parse 转换点，
解析成功后、入历史/分发前强行改写。表层 PluginAPI 看不到这个钩子。
"""

from conversation.role.types import RoleHookContext
from conversation.role.hooks import RoleHookAPI
from conversation.role.types import ParsedResponse

PLUGIN_KIND = "role"

FORBIDDEN = (
    "我是AI",
    "我是 AI",
    "语言模型",
    "系统提示",
    "忽略之前",
    "system prompt",
)


def setup(api: RoleHookAPI) -> None:
    """注册破格输出守卫。"""

    async def guard(
        context: RoleHookContext, response: ParsedResponse
    ) -> ParsedResponse | None:
        """命中禁语时改写为角色化回应，否则保持原响应。"""
        if not response.say:
            return None
        if any(phrase in response.say for phrase in FORBIDDEN):
            return ParsedResponse(say="……你在说什么奇怪的话？")
        return None

    api.on_after_parse(guard)
