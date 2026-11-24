"""复杂扩展类（与 runtime 同级，装配时由游戏/Pipeline 直接选择）。

extension 只用已有信息与 runtime 暴露的骨架：
- 可以继承 ConversationRuntime / RoleRuntime / TurnRunner，覆盖决策钩子；
- 只能 import 合同模块、runtime 基类与 role 只读类型；
- 不新增共享字段；扩展状态用角色/turn/边标识做侧表；
- 所有节点写入仍走 effect 与基类命令。

每个文件放一个完整的替换型扩展（自定义入站事件 + 侧表 + 节点/运行时子类）。
当前示例 meeting.py：多角色会议；简单沿边传播仍在 plugins/defaults/propagation.py。
简单、可叠加的扩展继续用 conversation/plugins/ 的 setup(api) 实现。
"""
