"""示例扩展：展示三类钩子 + 类型化事件订阅的写法。

约定：扩展模块暴露 setup(hooks) 函数，demo 通过 --extension 加载。
将来完整的插件加载器（扫描目录、两阶段提交、热重载）就建立在这个约定上。
"""

from npc_agent.shared.actions import MoveTo
from npc_agent.shared.messages import Message
from npc_agent.shared.turn import TurnCompleted


def setup(hooks) -> None:
    # 事件订阅：只看不动，异常会被总线隔离。按类型订阅，不手写字符串。
    async def log_turn(event: TurnCompleted) -> None:
        result = event.result
        print(f"  [扩展] 回合完成: {result.npc_id}，执行了 {len(result.executed)} 个动作")

    hooks.on_event(TurnCompleted, log_turn)

    # 闸门点：否决进入禁区的移动（fail-closed，本 handler 抛异常也会否决）
    async def block_forbidden(payload) -> bool:
        _npc_id, action = payload
        if isinstance(action, MoveTo) and action.target == "forbidden_forest":
            print("  [扩展] 闸门拦截：禁止进入禁忌森林")
            return False
        return True

    hooks.on_gate("before_action_dispatch", block_forbidden)

    # 转换点：截断过长玩家输入。只动尾部消息，不击穿前缀缓存。
    # 返回 None = 不修改；返回对象 = 替换载荷。
    async def limit_input_length(request):
        last = request.messages[-1]
        if last.role == "user" and len(last.content) > 200:
            request.messages[-1] = Message("user", last.content[:200] + "……")
            return request
        return None

    hooks.on_transform("before_llm_request", limit_input_length)

    # 转换点：解析前清洗原始输出。本地小模型常把 JSON 包在 markdown 围栏里，
    # 在这里剥掉，比让解析器容忍各种脏格式更干净（解析器保持 fail-closed）。
    async def strip_code_fence(raw: str):
        text = raw.strip()
        if text.startswith("```"):
            text = text.split("\n", 1)[-1]  # 去掉首行 ```json
            if text.rstrip().endswith("```"):
                text = text.rstrip()[:-3]
            return text
        return None

    hooks.on_transform("before_parse", strip_code_fence)