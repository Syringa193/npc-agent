"""默认组件（随框架提供，非核心，可替换）。

每个模块要么通过 install/setup 注册接缝，要么是装配方直接注册的默认内容
（default_actions）。纯输入侧工具不在这里（组索引见 inbound/groups.py）；
需要替换流程的复杂扩展不在这里（见 conversation/extension/）。

- default_actions：默认动作类型（Emote/MoveTo，由 install_actions 注册）；
- card_updates：角色卡白名单更新（update_card effect）；
- intake：基础接收（激活裁决 + 忙时顶替策略）；
- propagation：简单的提交后沿边话语传播；
- ordering：因果依赖就绪 / 全局单飞（SerialRule）；
- priority：优先级与按请求等待时间增长的 aging 排序；
- audience：定向发言/私聊过滤；
- edge_permissions：通道激活许可、话语可见性与改边取消；
- effect_guard：模型效果的 writes 限制与每回合配额；
- decision：判断器闸门。
"""
