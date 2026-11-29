"""组查询插件示例：经 setup(api) 注册只读 group_members 工具。

GroupRouter 本身是输入层工具（inbound/groups.py）；本插件演示如何把输入侧
索引通过工具的只读查询暴露给角色。插件可加载/卸载，不拥有角色状态。
"""

from inbound import GroupRouter
from conversation.plugins import PluginAPI
from conversation.role.types import ToolResult

router = GroupRouter()


def configure(config: dict) -> None:
    """从宿主配置加载组索引。"""
    for group_id, members in config.get("groups", {}).items():
        router.add_group(group_id, members)


def setup(api: PluginAPI) -> None:
    """注册只读 group_members 工具。"""

    async def group_members(call, role_id: str) -> ToolResult:
        """返回指定组的成员列表。"""
        group = str(call.arguments.get("group", ""))
        return ToolResult(call.call_id, True, {"members": router.members(group)})

    api.register_tool("group_members", group_members)
