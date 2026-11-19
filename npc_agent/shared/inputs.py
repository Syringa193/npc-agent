"""入站中性事件：游戏适配层把想让我们知道的事转换成这些类型。

对话层不知道游戏里发生了什么，也不知道“玩家说话/做动作”这类语义——
一切由游戏决定传不传、传什么。一个动作可以被当作直接对话传进来，一堆
对话也可以一个字都不传。

信号分类学（2 面 × 3 类，按生效时机与权威切分）：
- 数据面（排队，经准入，改变角色"知道什么"）：
  - 感知事实 PerceivedEvent：可能开回合，带 kind/salience/llm_worthy/urgency；
  - 廉价状态 StateUpdate：不开回合，写游戏状态；
- 控制面（立即生效，不排队，改变"机器怎么跑"）：
  - 结构 open_role / DespawnRole / UpdateEdge：节点与边；
  - 配置 SetStartMode / PatchRole：启动模式、角色卡内容与配置袋、策略参数；
  - 活动 initiate / Interrupt / apply_internal_effect：显式让某角色做某事。
策略的*实现*是插件代码（装配期注册），永远不作为信号传入；游戏只能传
*策略选择+参数*（PatchRole 改 plugin_config/queue_config，选用已注册策略）。

PerceivedEvent.urgency 决定新输入如何对待目标在途工作（见 shared.intent）：
abort/steer/queue 逐事件生效；barrier 是批次级，由数据面串行锁保证。空值保持
kind 默认行为。

不是每个事件都值得调 LLM：
- PerceivedEvent 是角色感知到的一条事实；kind 的语义由游戏定义（框架只约定
  DIRECT_ADDRESS 表示“直接指向该角色”，用于对话历史与回复意图）；
  llm_worthy=False 表示连激活判断都不做（廉价路径）；
- StateUpdate 只更新游戏状态，不调 LLM；
- Interrupt 中止某角色当前回合和排队回合，不影响下一回合。

角色“知道什么”由游戏决定：游戏把角色可见的知识放进 get_role_view 或自定义
上下文 contributor，框架不内置信念/记忆存储。感知由游戏适配层负责（谁看见/
听见），框架不假设视野模型；做不到逐角色感知的游戏可以先广播，再在激活策略
里过滤。
"""

from dataclasses import dataclass, field
from typing import Any

from npc_agent.shared.start_mode import StartMode


class EventKind:
    """感知事件类型常量。用字符串保持内容与传输简单。"""

    DIRECT_ADDRESS = "direct_address"  # 直接指向该角色；动作/话语由游戏定义
    HEARD_SPEECH = "heard_speech"
    SAW_ACTION = "saw_action"
    WORLD_CHANGE = "world_change"
    TIMER = "timer"


@dataclass(frozen=True)
class PerceivedEvent:
    """一个角色感知到的事实。role_id 是感知者，不是事件发起者。

    source_id 标记谁引起的（外部来源/其他角色/世界）；kind 由游戏定义语义；
    salience 是游戏给的显著度提示，激活策略可以直接用它做第一层过滤；
    llm_worthy=False 时连激活判断都不做（廉价路径）。
    """

    role_id: str
    kind: str
    description: str
    source_id: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)
    salience: float | None = None
    llm_worthy: bool = True
    urgency: str = ""


@dataclass(frozen=True)
class StateUpdate:
    """世界状态变化 -> 只更新游戏状态，不调 LLM。"""

    updates: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SetStartMode:
    """控制面：修改角色启动模式，立即生效。"""

    role_id: str
    mode: StartMode
    reason: str = ""


@dataclass(frozen=True)
class Interrupt:
    """中止某角色当前回合和排队回合；没有回合时无副作用。"""

    role_id: str
    reason: str = "interrupted"


@dataclass(frozen=True)
class DespawnRole:
    """控制面：移除角色，取消其回合并归档角色。"""

    role_id: str
    reason: str = "despawned"


@dataclass(frozen=True)
class UpdateEdge:
    """控制面：增删一条角色消息边；config 为空表示删除。

    边由 runtime 控制面增删；config 是插件解释的权限/语义参数（核心不解释）。
    游戏可以在运行中收权/放权（剧本时间轴），而不必伸手进对话层内部对象。
    """

    source_id: str
    target_id: str
    config: dict[str, Any] | None = None
    reason: str = ""


@dataclass(frozen=True)
class PatchRole:
    """控制面：运行期 patch 角色卡（内容 + 配置袋），立即生效，不开回合。

    card 是对 RoleCard 已声明字段的补丁：标量/列表字段直接替换，四个
    *_config 字典字段做合并（未知键忽略）。框架不解释内容语义，只应用字段；
    应用后 contributor / 插件 / 调度策略按新卡读取。启动模式仍走 SetStartMode。
    注意：store 只持久化历史与启动模式，卡补丁作用于本次运行的活角色。
    """

    role_id: str
    card: dict[str, Any] = field(default_factory=dict)
    reason: str = ""


InboundEvent = (
    PerceivedEvent
    | StateUpdate
    | SetStartMode
    | Interrupt
    | DespawnRole
    | UpdateEdge
    | PatchRole
)
