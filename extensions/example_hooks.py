"""示例扩展：接口层插件（第一层）——边界闸门 + 只读事件订阅。

PLUGIN_KIND = "interface"：api 是 InterfaceAPI，由 Pipeline 持有，只暴露
输入/输出边界闸门与事件流。表层能力注册（工具/节点/边/调度）属于 surface
插件（见 group_router_plugin.py）；角色内部钩子属于 role 插件（role_guard.py）。
"""

from npc_agent.interfaces import ActionContext, InterfaceAPI
from npc_agent.shared.actions import MoveTo
from npc_agent.shared.turn import TurnCompleted

PLUGIN_KIND = "interface"


def setup(api: InterfaceAPI) -> None:
    # 事件订阅：只看不动，异常会被总线隔离。按类型订阅，不手写字符串。
    async def log_turn(event: TurnCompleted) -> None:
        result = event.result
        print(f"  [扩展] 回合完成: {result.role_id}，执行了 {len(result.executed)} 个动作")

    api.on_event(TurnCompleted, log_turn)

    # 接口层闸门：否决进入禁区的移动（fail-closed，本 handler 抛异常也会否决）
    async def block_forbidden(context: ActionContext) -> bool:
        if (
            isinstance(context.action, MoveTo)
            and context.action.target == "forbidden_forest"
        ):
            print("  [扩展] 闸门拦截：禁止进入禁忌森林")
            return False
        return True

    api.on_before_action_dispatch(block_forbidden)