"""对话层：跨层合同、静态角色域与“中性信号→回合→输出”的执行机制。

Role 拥有角色状态，RoleRuntime 拥有准入，Turn 叫号后拥有执行与 settle；graph、
scheduler、plugins 和 extension 只提供可组合机制，不替游戏决定语义。适配器只能
import 合同模块，实现包保持上层→下层依赖；effect 是跨角色改节点的唯一途径，
event 是 runtime 门面方法，核心不引入 flow/epoch/barrier 时序协议。
"""
