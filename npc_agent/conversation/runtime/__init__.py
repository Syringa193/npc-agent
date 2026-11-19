"""runtime：对话层唯一的输入/输出膜、逻辑时间与跨域协调者。

- runtime：ConversationRuntime（公开端口、调度中介、传播/输出）
- signals：外部信号分流（SignalRouter）
- epoch / plan / step：epoch、执行计划与固定相位 StepEngine
- role_runtime / role_state / turn_state / turn_runner：角色动态状态与回合执行
- plugin_views / output_gateway / control / initiative / lifecycle：只读视图、
  出口与控制面

graph 只提供静态拓扑；scheduler 只提供资源许可；role 只提供持久领域。
"""

from .runtime import ConversationRuntime

__all__ = ["ConversationRuntime"]
