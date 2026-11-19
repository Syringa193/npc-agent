"""npc-agent：游戏角色对话 agent 骨架。

顶层 = 三层 + 接口 + 共享契约：
    shared/        跨膜中立契约：输入事件/意图/动作/响应/消息/上下文块/回合事件
    interfaces/    接口层（第一层）：BoundaryHooks + InterfaceAPI + types.py
    inbound/       输入层：游戏端口、InputAdapter 协议 + 广播/direct 适配助手
    conversation/  对话层：runtime（唯一膜 + 协调）+ graph 静态拓扑 + scheduler + role
    outbound/      输出层：动作闸门、中性响应转游戏行为
    pipeline/      组合 inbound/outbound 与对话层；只传话，不碰内部实现

三层插件各有一个 types.py 集中本层载荷：
    interfaces/types.py / conversation/plugins/types.py / conversation/role/types.py
平行层共用的数据面与观测类型才放 shared；内层专用类型不上浮。

对话层分表里两层：
- 外层 = runtime + graph + scheduler + plugins。runtime 是唯一输入/输出膜和
  协调者，持有 RoleRuntime、epoch/step、表层插件、控制面与主动发起入口。
  graph 只保留静态拓扑与消息信封；scheduler 只发资源许可；插件目录在
  conversation/plugins，由 runtime 持有实例。
- 里层 = role 域，自包含 card/profile/history/view/services/agent/agent_loop/
  effect_registry/manager/hooks/context/provider/store。Role 只管静态信息与对话历史；
  记忆/信念/关系/心情等不内置，由 hooks/contributor 扩展。RoleRuntime 是唯一
  写桥；RoleAgent 是内部回合引擎。

游戏是权威：对话层不知道玩家、动作或游戏内发生了什么，只处理游戏开发者
主动传进来的中性事件；传不传、传什么、是否算直接对话都由游戏决定。角色
“知道什么”由游戏经 get_role_view 或自定义 contributor 提供。

根模块（参考件，可替换）：
    content.py        内容加载（世界观/角色卡 JSON，内容与代码分离）
    text_game.py      TextGame 参考引擎（demo 用，可替换）
    observability.py  类型化事件日志（JSONL），供观测
"""

__version__ = "0.32.0"