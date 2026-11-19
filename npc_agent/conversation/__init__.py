"""对话层：外层 runtime（协调 + 调度 + 插件）与里层 role 域。

外层：
- runtime/   唯一输入/输出膜与协调者：信号分流、epoch/step、RoleRuntime、
             回合执行、控制面与活动入口；
- graph/     静态拓扑：成员、边、消息信封（无时间/状态/插件）；
- scheduler/ 纯调度：QueuePolicy/TurnRequest、队列、lane、规则、预算、LLM 槽；
- plugins/   表层插件基础设施（host/api/gates/tools/projection）与 reference 参考插件。

里层：
- role/      自包含角色域：card/profile/policies/view/role/services/agent/
             agent_loop/effects/manager/hooks/context/provider/store。
             Role 只管静态信息与对话历史；记忆等由 hooks/contributor 扩展。

protocols.py 是跨模块叶子协议；RoleRuntime（runtime/role_runtime.py）是表里
唯一桥。控制面归 runtime，不经图；接口插件归 interfaces，角色钩子归
role/hooks，三层各归其主、不跨层引用。
"""