"""npc-agent：游戏 NPC 对话 agent 骨架。

顶层 = 三层 + 一个共享文件夹（层间交流的中性定义）：
    shared/        层间共享：中性契约（事件/动作/消息/上下文块）+ 回合观测 + 钩子总线
    inbound/       输入层：适配外界游戏，提取信息传入内部（读状态/事件/校验）
    conversation/  会话层：NPC 信息存储 + 上下文组装 + agent 循环 + provider
    outbound/      输出层：不可信输出校验 + 中性动作转游戏行为

根模块：
    pipeline.py    编排根：接线三层（唯一同时依赖三层的地方）
    content.py     内容加载（世界观/角色卡 JSON，内容与代码分离）
    game.py        TextGame 参考引擎（实现输入/输出协议，demo 用，可替换）

依赖方向：inbound/conversation/outbound -> shared，绝不反向；层内子块只依赖
shared 与自己的下游协议。会话层内部三条缝（context/agent/provider）各自可替换。
"""

__version__ = "0.2.0"