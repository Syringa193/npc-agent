"""对话层：类型枢纽 + 执行机制包 + 静态 role 域 + 调度与插件。

- 合同模块（conversation 根）：types.py 类型枢纽；actions.py 动作词汇 +
  注册表；turn_events.py 观测订阅 schema；events.py/hook_bus.py 横切设施。
  适配器可 import 合同模块，不可 import 实现；合同模块是层内叶子。
- runtime/：执行机制。runtime.py 唯一门面；role_runtime.py 节点动态外壳
  （SlotState）；turn.py 回合状态与执行（TurnState/TurnRunner）；
  output.py 输出信封与网关（TurnOutput/OutputSink/OutputGateway）；
  views.py 只读端口 + PluginViews。
- extension/：复杂扩展类（与 runtime 同级，装配期由 Pipeline 选类）；
  只依赖合同模块、runtime 基类与 role 只读类型。
- role/：静态角色域（卡/历史/agent/context/provider/store/hooks）与 role 域
  叶子协议（protocols.py）；role/types.py 存卡/视图/策略/贡献者/工具钩子载荷；
  ContextBuild 随 context/builder.py。
- graph/：静态拓扑：成员与边（纯通道，无消息层）。
- scheduler/：纯调度（TurnRequest 在 conversation/types.py）。
- plugins/：表层插件基础设施与 defaults 默认组件。

Role 是角色状态的唯一写入口；RoleRuntime 提供节点内串行的记录/取消命令，
效果处理器在 receive_effect 的执行上下文里调用 Role 公共写方法。event =
runtime 门面方法；effect = 改节点的唯一途径。核心没有 flow/epoch/barrier 时序机。
"""
