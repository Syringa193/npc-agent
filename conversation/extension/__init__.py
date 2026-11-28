"""复杂扩展类（与 runtime 同级，装配时由游戏/Pipeline 直接选择）。

extension 只用已有信息与 runtime 暴露的骨架：
- 可以继承 SingleRuntime / RoleRuntime / Turn，覆盖决策与执行钩子；
- 只能 import 合同模块、runtime 基类与 role 只读类型；
- 不新增共享字段；扩展状态用角色/turn/边标识做侧表；
- 所有节点写入仍走 effect 与基类命令；角色不能给自己发 effect。

每个扩展按“一个完整替换流程”组织，可以是单文件或包。当前 meeting/：多角色会议；
简单沿边传播在 graph/propagation.py，边信息修改在 graph/routing.py，会话私有子图在
graph/subgraph.py。简单、可叠加的扩展继续用 conversation/plugins/ 的 setup(api) 实现。
"""
