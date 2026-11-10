"""会话层：NPC 信息存储 + 上下文组装 + agent 循环 + provider。

对外是一层（负责"一个 NPC 的一次对话"），对内保住三条缝：
context（组装）/ agent（循环）/ provider（api）各自可替换、可独立测试。
types/ 放子块之间交流的定义；session/ 是有状态外壳（历史、锁、阶段）。
"""