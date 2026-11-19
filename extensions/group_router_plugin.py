"""GroupRouter 作为真插件：经 setup(api) 注册只读 group_members 工具。

演示扩展 API 的能力注册：GroupRouter 不再是 demo 手工接线的固定步骤，
而是一个可加载/可卸载的插件。游戏用 --extension 加载它，角色即可调用
group_members 查询组成员（只读，不拥有角色状态）。
"""

from npc_agent.conversation.plugins.reference.group_router import GroupRouter
from npc_agent.conversation.plugins import PluginAPI
from npc_agent.shared.tool_contracts import ToolResult

router = GroupRouter()


def setup(api: PluginAPI) -> None:
    async def group_members(call, role_id: str) -> ToolResult:
        group = str(call.arguments.get("group", ""))
        return ToolResult(call.call_id, True, {"members": router.members(group)})

    api.register_tool("group_members", group_members)