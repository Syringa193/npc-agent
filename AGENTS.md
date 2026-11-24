# npc-agent 项目指南（v0.70.0）

> 版本：**0.70.0** ｜ 基线日期：2026-11-24
> 离线测试：**116 个全部通过** ｜ 场景：**9/9** ｜ demo + 4 示例插件冒烟通过
> 文档分工：本文件描述“现在是什么、怎么改”；`PLAN.md` 记录设计依据、
> extension 判断、未排期路线和版本演进。两者冲突时以代码和本文件为准。

## 0. 一页速览

**是什么**：一个可扩展、低耦合的游戏 NPC 对话 agent 框架。以插件形式被游戏调用，
游戏是权威驱动；框架只负责“中性信号 → 回合 → 输出”的机制与注册点。

**不是什么**：

- 不知道玩家/动作/游戏语义，不做消息去重；
- 默认不允许内部节点互相交流；不内置记忆/信念/关系/心情/检索/摘要/规划；
- 不内置因果顺序、批次屏障、同角色多请求、优先级、定向发言；
- 不追求向后兼容（demo 级最新版本，允许干净破坏）。

**六条核心 invariant**（核心必须保证，其余皆插件）：

1. **游戏权威**：节点知道什么、何时被告知，全由游戏决定。
2. **信息与工作分离**：感知到达即记录（观察入历史）；是否开工是另一个决定。
3. **单槽位**：一个节点同一时刻最多一个请求（queued 或 running）；新激活默认顶替。
4. **并行默认**：一条外部输入激活多个节点时，各自独立、并行执行，上限 = 执行槽数 N。
5. **FIFO 调度**：全局一条等待队列 + N 个匿名槽；默认先到先得。
6. **effect 唯一改节点通道**：节点只有一个入口 `receive_effect`，注册表分发。

**关键入口**：

| 入口 | 位置 |
|---|---|
| 系统组合根 | `pipeline/core.py` |
| 默认栈预设 | `pipeline/presets.py`（minimal / standard / causal / full） |
| 显式通道装配 | `pipeline/channels.py`（ChannelPlan：拓扑 + 权限） |
| 对话层唯一门面 | `conversation/runtime/runtime.py` |
| 节点动态外壳 | `conversation/runtime/role_runtime.py` |
| 执行机制包 | `conversation/runtime/`（runtime / role_runtime / turn / output / views） |
| 静态角色域 | `conversation/role/` |
| 类型枢纽 | `conversation/types.py` |
| 根合同模块 | `conversation/` 的 actions / turn_events / events / hook_bus |
| 复杂扩展 | `conversation/extension/`（装配期由 Pipeline 选类） |
| 导入边界护栏 | `tests/functional/test_architecture.py` |

## 1. 设计原则（改动前必读）

1. **游戏权威**：角色获取信息的唯一正规途径是外界；传不传、传什么、是否直接对话由游戏决定。
2. **核心简单**：默认不判断语义、不传播、不排序、不记忆；只做机制与数据完整性。
3. **扩展不能更难**：常见功能必须能用插件实现；做不到时先补**通用接缝**（§6），
   不往核心塞语义。
4. **无去重**：消息重复/丢失由开发者的建图与输入设计负责。
5. **类型最小可见**：内层专用类型不外露；跨层共用合同归 conversation；适配器
   只 import 合同模块，读写仍走门面与 effect。
6. **无向后兼容**：可以直接重命名/删除；同步更新 examples、tests、文档。
7. **真实模型密钥只走环境变量**：`NPC_LLM_BASE_URL` / `NPC_LLM_API_KEY` /
   `NPC_LLM_MODEL`，禁止硬编码。
8. **稳定机制用字段，开放内容用 payload**：角色 id、投递、回合身份等稳定变量
   直接声明；游戏新增的信息、角色变量与插件语义进入开放数据袋，不预设内容分类。

### 1.1 用组件需求矩阵判别“核心是否够用”

“主体最简”不等于代码最少或入口最少，而是**保留组合所需的稳定机制，同时让功能扩展只改自己的文件**。
判别时先列出功能需要的组件，再决定组件属于核心、插件、角色钩子还是 extension：

| 功能 | 需要的组件 |
|---|---|
| a | 1、3 |
| b | 1、2 |
| c | 2、3 |
| d | 1、2、3、4 |
| e | 1、2、3、5 |
| f | 1、2、3、4、5、6、7 |
| g | 1′、2、3、4′、5、6、7′ |

其中 1′、4′、7′ 是对应组件的变体。按职责可理解为：1、2、3 是主体稳定机制；
4、5 是可组合插件；6、7 是 runtime 内置且独有的信息；g 需要替换 1、4、7 的流程，
因此属于 runtime 变体（extension）。编号只表达依赖关系，不对应现有具体模块。

新增能力时用以下问题检查设计：

1. **核心是否过简**：删除某机制虽能减少代码，但是否迫使每个插件重复保存状态、解析魔法字段或绕过公开接口？
2. **接缝是否归位**：横切规则应注册在插件 API，角色上下文/模型/工具规则注册在 role hooks，
   执行骨架变体才使用 extension；不能让插件修改 runtime 或其他插件。
3. **数据是否可组合**：跨层载荷使用明确合同；`meta`/`payload` 只承载开放语义，不能成为隐藏控制协议。
4. **实现是否只改自身**：理想插件只新增自己的实现与 setup 注册；若必须改核心，先补通用接缝，
   否则重新判断它是否属于 extension。
5. **核心是否过胖**：可替换语义、默认策略和业务编排不进入核心；核心只保留不变量、数据完整性与固定调用相位。

## 2. 总体分层与边界

### 2.1 由外向内

```text
游戏引擎
  ↕ GameInputPort / GameOutputPort（Protocol 端口）
inbound 适配器                         outbound 分发器
        └──────────→ Pipeline（组合 + 传话）←──────────┘
                              ↕
                  ConversationRuntime（唯一对话门面）
                  ├─ graph：静态成员与纯通道边
                  ├─ scheduler：一条 FIFO + N 个匿名执行槽
                  ├─ RoleRuntime×N：单槽位 / 顶替 / generation / receive_effect
                  │    └─ Role：卡 + 档案 + 历史 + 服务
                  │         └─ RoleAgent：context → provider → parse → tools
                  └─ plugins：闸门 / 顶替策略 / 调度规则 / effect handler / 路由
```

graph 只保存成员和边。节点不知道拓扑；提交后是否传播由订阅 `HistoryCommitted`
的插件自行查边并投递 effect。`GameInputPort` 只要求角色视图读取；世界状态读取
与廉价状态更新分别是可选的 `WorldStatePort` / `StateUpdatePort` 能力。

### 2.2 六个容易混淆的概念

| 概念 | 是什么 | 流向 |
|---|---|---|
| **event** | 对 runtime 自身的修改，概念上就是门面方法调用，没有 Event 类 | 直接改 runtime（结构类）或生成 Effect（节点类） |
| **effect** | 改变节点的唯一命令对象 | `deliver_effect` → 目标 `RoleRuntime.receive_effect` |
| **turn** | 一个节点从触发到提交的一次完整工作 | 激活/排队 → `RoleAgent` → 历史/输出 |
| **action / Say** | 回合结束后交给游戏执行的输出 | `outbound` 分发器 → `GameOutputPort` |
| **tool** | 回合内 LLM 调用的能力 | role agent 循环 → `ToolGateway` → 回填给模型 |
| **history / LLM message** | `HistoryEntry` 是中立持久记录；`Message` 只是模型请求消息 | 历史由 contributor 渲染为 LLM 消息 |

要点：**effect 改内部节点，action 驱动外部游戏，tool 在回合内调用，say 是文本输出**。
这些概念不能互相替代。

### 2.3 依赖方向（由架构测试守护）

| 模块 | 允许依赖 |
|---|---|
| `interfaces/` | conversation 合同模块 + interfaces |
| `inbound/` | conversation 合同模块 + inbound |
| `outbound/` | conversation 合同模块 + interfaces + outbound |
| `conversation/extension/` | 合同模块 + runtime/scheduler 基类 + role 只读类型 |
| `conversation/` | conversation（不依赖 interfaces/inbound/outbound/pipeline） |
| `pipeline/` | 全部（组合根；通过 `runtime_cls` 接收扩展类） |

适配器可以 import **合同模块**来构造和读取数据，但不得 import **实现模块**
（runtime / role_runtime / turn / role / plugins 等）；读写入口仍是 `runtime.py` /
`role.py`。内层永不 import 外层。合同模块本身是层内叶子：只依赖合同模块，
不依赖实现或子域（TYPE_CHECKING 的纯类型导入不计）。

对话层内部：`graph` / `scheduler` / `role` 两两不依赖，也不依赖 runtime 执行机制 /
plugins；`plugins` 不依赖 runtime 执行机制（runtime import plugins，反向会循环），
可用合同模块 + graph + scheduler 规则合同 + types 枢纽 + role 的只读接口类型。`extension` 依赖
runtime/scheduler 基类与合同模块；runtime/plugins 永不 import extension。
执行机制统一收在 `conversation/runtime/`，护栏按 runtime 包前缀守护。

### 2.4 跨层读取规范

- 同层内部可以直接读数据；跨层读取只能调用目标层公开的管理者/查询接口。
- **role 域**：跨层读取统一走 `Role.view()` → `RoleView`；全量历史用
  `Role.history_snapshot()`；写操作走 Role 公共方法，节点内效果处理器在
  RoleRuntime 的串行入口中调用（卡更新即由 `card_updates` 组件直接调用角色方法）。
- **plugins**：角色读 `RoleView` 快照（目录端口 `RoleViews`），全量历史用
  `RoleViews.history()`，角色已知游戏视图用 `PluginViews.game.role_view()`；
  运行时读 `ReadOnlyRoleRuntime`（含 `current_request`）。没有第二种“只读角色”包装。
- **pipeline**：只装配与传话，不返回活 `Role`；观察走公开查询。
- 测试与场景同样通过公开查询观察。

## 3. 合同、类型与代码规范

### 3.1 类型归属

| 位置 | 内容 |
|---|---|
| `conversation/types.py` | 全部跨层/跨子域中性数据合同 + 插件接缝载荷：回合身份、Effect/EffectRegistry/EffectCodec、感知输入、HistoryEntry、InboundDrop、LLM 消息、上下文块、工具调用/ToolSchemaProvider、RoleResponse、TurnPhase/TurnResult、TurnRequest、PreparedTurn、ActivationContext 等 |
| `conversation/actions.py` | 文本通道 `Say` + ActionCodec/DataclassActionCodec + 开放动作注册表 |
| `conversation/turn_events.py` | 外部按类订阅的观测 schema |
| `conversation/events.py` / `hook_bus.py` | 跨层横切设施 |
| `conversation/role/types.py` | 角色卡/视图/策略、AgentTurnOutcome、RoleHookContext、ContextContributor、工具钩子载荷 |
| `conversation/role/protocols.py` | role 域叶子协议 |
| `conversation/scheduler/rules.py` | SchedulerRule 协议 + FifoRule/CompositeRule + ORDER/READY 策略类型 |
| `conversation/role/provider/base.py` | LLMProvider 协议 |
| `conversation/role/store/contracts.py` | RoleStore 协议 |
| 实现模块内部 | 只在该产出文件里使用的 DTO 与机器（如 TurnState/TurnRunner、SlotState、TurnOutput/OutputGateway、ContextBuild） |

适配器可 import `types.py` 等合同模块构造/读取数据，但不得 import 实现模块。
插件不能 import runtime，所以 EffectResult / ActivationContext / InitiateContext /
ReplaceContext 等接缝载荷即使引用少也留在 `types.py`。

### 3.2 主要合同

- `Effect(source_id, target_id, kind, data, intent, activate, reason, meta)`；
  核心内置 kind：`perceive` / `cancel` / `activate`。`data` 给 handler，`meta`
  给调度/插件；`intent`/`activate` 是稳定控制字段，不再与内容字段重复。
  handler 接收窄 `EffectTarget`，可同步或异步返回 `EffectResult`。
- `EffectReceipt(effect, accepted, reason, turn_result)`：可信 `deliver_effect` 的回执。
  accepted 只表示 handler 受理，不表示一定启动回合；闸门拒绝或 deferred 都受理，
  但 `turn_result=None`，原因分别为 `gate_rejected` / `deferred`。handler 异常
  被隔离为 `accepted=False/reason=handler_error`，不会截断已提交回合的输出。
- `EffectDrop(effect, reason)`：路由中间件带原因丢弃；返回 None 则记录 `route_drop`，
  中间件异常则记录 `route_middleware_error`。
- `InboundDrop(event, reason)`：输入中间件带原因丢弃；返回原事件表示不变。
- `ActionCodec` / `EffectCodec` / `ToolDefinition`：动作、可声明效果与工具的解析、
  校验和 schema 由注册项自己拥有，核心解析器只分发。
- `PerceivedEvent(role_id, payload, source_id, intent, can_activate, meta)`：
  内容与新增变量全部进入开放 `payload`；`meta` 透传给调度/插件，不写入历史。
- `HistoryEntry(kind, payload, source_id, meta)`：中立持久历史；observation/dialogue
  只是内部记录类型，不是游戏输入分类。
- `Message(role, content, tool_calls, tool_call_id)`：纯 LLM 请求消息，由 contributor
  从历史与当前触发载荷渲染。
- `RoleCard` 保留默认对话字段，同时提供开放 `data`；自定义角色变量与卡更新进入 `data`。
- `ContextPolicy` 只保留通用排序/裁剪与 `allowed_sources`；来源专属参数进入 `options`。
- `RoleResponse(say, actions, effects)`；解析器在 `conversation/role/agent/agent_loop.py`。
- `TurnToken(turn_id, role_id, turn_seq, generation)`：回合身份；generation 只淘汰
  本节点旧回合。
- `TurnRequest(role_id, intent_kind, token, trigger, meta, enqueued_at)`：节点↔调度器合同；
  `enqueued_at` 使用单调时钟，供 aging 按每条请求的实际等待时间排序。
- `TurnPhase`：单回合粗粒度观测相位，不是全局相位机。
- `AgentTurnOutcome`：RoleAgent 的产物（含工具副作用事实）；提交与交付由
  RoleRuntime/OutputGateway 完成。
- `PreparedTurn`：模型生成后、提交前的完整回合；S11 策略可改写或拒绝。
- `RoleHookContext`：角色钩子的 role_id、TurnToken 与 intent_kind，供并发插件按回合维护状态。
- `TurnResult(role_id, response, executed, blocks, turn_id, turn_seq, intent_kind,
  spoke, metrics, effects)`：对外回合结果与 `TurnCompleted` 载荷。

### 3.3 命名约定

- `Effect`：改节点的统一命令；`EffectResult(activate, reason, detail)` 是 handler 返回值。
- `PerceivedEvent`：外部感知的投递信封；稳定控制字段与开放 payload 分离。
- `TurnRequest`：RoleRuntime 交给调度器的唯一请求形态。
- `TurnToken`：回合身份；`TurnState`：节点内部的回合执行态。
- `TurnPhase`：单回合观测相位；`SlotState`：节点槽位只读投影。
- 没有 `ActivationState`（三态）、`urgency`（四档）、flow/epoch/barrier 时序机。

### 3.4 字段、方法与 docstring

- **属性排序**：身份 → 少变属性 → 可空属性 → 默认功能属性 → 插件扩展属性。
  带默认值字段不能排在必填字段前；必要时用 `kw_only=True`。字段顺序首先是阅读顺序。
- **方法排序**：构造 → 身份 → 接线 → 执行 → 写 → 读 → 持久化/管理。
- **生命周期成对相邻**：open/close、load/save、on_X/X、request_abort/reset_abort 等。
- **helper 靠近调用者**：私有辅助方法紧挨使用它的公开方法。
- **每个定义都要 docstring**：模块、类、函数、方法（含私有）都写一行说明。
- 调整顺序时同步更新所有构造点、测试与文档。

### 3.5 文件命名

- 文件名描述内容，不描述流程阶段：`role_agent.py`（不是 turn.py）、
  `policy_chains.py`（不是 gates.py）、`causal_propagation.py`（不是 propagation.py）。
- 同一层内的实现文件 basename 唯一，避免 `ports.py` / `turn.py` 这类散落同名。
- `api.py` 与 `types.py` 是按层命名的公开入口/类型枢纽，允许跨目录同名；
  归属由所在目录表达（如 `plugins/api.py`、`interfaces/api.py`、`role/hooks/api.py`）。
- 测试场景名必须能独立辨认，不能只沿用插件名。

## 4. runtime 执行机制

### 4.1 唯一门面

`ConversationRuntime` 是对外唯一对话门面。方法分四组：

- **结构类 event**：`open_role` / `close_role` / `update_edge` /
  `set_scheduler_rule` / `register_inbound_handler`。直接改 runtime 自身。
- **节点类 event**：`perceive_role` / `cancel_role` / `initiate_role` /
  `deliver_effect` / `submit` / `submit_batch`。生成 Effect 交给目标节点。
- **投递与查询**：`deliver_effect`（唯一投递路径，先过路由中间件，返回 EffectReceipt）、
  `wait_idle`、`get_role_view` / `get_role_history` / `list_role_ids` / `list_role_runtimes` /
  `get_saved_role` / `snapshot`。
- **令牌**：`new_turn_token`；序号只做观测戳与稳定排序，无因果语义。

`update_edge` 只改拓扑并发 `EdgeChanged`；权限丢失等取消动作由 edge_permissions
插件订阅后自行投递 cancel effect。入站 boundary gate 由 Pipeline 注入 runtime，
所有 submit/perceive 路径都先过 gate。`close_role` 先取消节点工作，再移除拓扑成员并归档；
提交后的关闭只发 `CompensationNeeded(close_postcommit)` 事实。

Pipeline 对外提供同名薄封装（`submit` / `submit_batch` / `perceive_role` /
`open_role` / `close_role` / `update_edge` / `cancel_role` / `deliver_effect` /
`initiate_role` / `wait_idle` 等）。`make_role_hooks_api` 在 Pipeline 组合根创建，
runtime 不再装配角色服务。

### 4.2 回合生命周期

```text
外部感知 / 主动发起 / 插件 effect
  → submit 信号先过 inbound middleware + boundary gate（直接 perceive 只过 gate）
  → 目标节点 receive_effect（每节点串行）
  → EffectRegistry 分发 → EffectResult
  → 若请求开工：S1/S2 闸门 → S10 忙时策略
  → 顶替或入队 → TurnRequest + TurnToken
  → Scheduler 发放执行槽
  → RoleAgent：context → provider → parse → tools
  → PreparedTurn → S11 提交前策略 → 校验 generation
  → 提交：写历史 → HistoryCommitted
  → 投递响应声明的 effects → OutputGateway 交付
  → TurnCompleted / TurnAborted
```

`turn` 不是一个持久类，而是一条生命周期；相关类型各司其职：

- `TurnToken`：身份与失效版本；
- `TurnRequest`：交给调度器的工作请求；
- `TurnState`：节点内部 phase/令牌/任务/中止标志；
- `AgentTurnOutcome`：RoleAgent 的产出；
- `TurnResult`：对外可观测结果；
- `TurnPhase`：单回合粗粒度观测。

### 4.3 单槽位与数据完整性

- 节点状态：idle / queued / running，由当前令牌与排队请求引用派生。
- 新激活到达忙节点：默认 **replace**（取消运行中（提交前）/ 丢弃排队中，新请求
  入队尾）。S10 顶替策略可返回 **defer**：核心不动当前工作，插件缓冲触发、提交后
  经 `Effect(kind="activate")` 重提交（intake 默认组件就是这样实现温和接收）。
- 单槽位是核心 invariant；同角色多请求/排队交给插件（defer + 自行缓冲）。

数据完整性机制（缺一不可）：

1. **先记录后排队**：观察先入历史并立即 `save()`，请求只是可丢弃工作意图 →
   排队顶替或 intake 拒绝都不丢已到达信息。
2. **generation**：每次顶替 +1；提交前校验，过期 LLM 结果绝不提交。
3. **每节点 intake 串行**：并发 effect last-wins，槽位不被破坏。
4. **原子提交点**：S11 提交前策略 → 校验 generation → 写历史 → 标记；之后投递
   effects 与输出，不可撤回。
5. **请求生命周期**：顶替按状态原子地出队或取消，无幽灵请求。
6. **补偿事实**：`CompensationNeeded.kind ∈ {output_failed, tool_side_effect,
   close_postcommit}`；核心只发事实不补偿。
7. **快照读**：上下文读 `history_snapshot`。
8. **回执落地**：被顶替/取消的 submit 回执以 None 结束。

已交付输出与工具副作用物理上不可撤回；核心只发补偿事实，这是诚实边界。

### 4.4 Scheduler

- 一条全局 FIFO + N 个匿名执行槽（`max_concurrent_turns` 一个旋钮）。
- 插件分别注册 `register_scheduler_order` 与 `register_scheduler_readiness`；
  宿主用 `CompositeRule` 组合：ORDER 按注册顺序稳定排序，READY 全部通过才就绪。
- 默认纯 FIFO、全部就绪；派发时取排序后的**第一个就绪**请求，N 槽并行；
  就绪变化时插件调 `views.scheduler.wake()` 重扫。
- ordering、priority、serial 可同时安装，分别只拥有 READY、ORDER、READY 职责。
- 顶替时 `cancel_queued(role_id)` 原子出队；回执 None。
- `wait_idle`：无运行中且无可派发请求（插件持留的排队不算忙）。

### 4.5 输出

- 回合提交即交付：先完成先输出，不等兄弟回合、不打包批次。
- 模型声明的 effect 由 TurnRunner 盖 `origin_turn_id`；路由丢弃或 handler 不受理时
  不计入 `TurnResult.effects`，attempted/dropped 计数保留审计信息。
- `OutputSink.dispatch(role_id, response, turn_id)` 原子交付；失败发补偿事实。
- 文本与动作按回合原子交付，不做流式半成品。
- 空输出（`say` 为空且无动作）跳过交付，但仍发 `TurnCompleted`。
- 交付即最终结果，之后只能补偿。

## 5. Role 域

```text
Role（门面）           card / profile / history / services / effects / actions
RoleAgent（回合引擎）   agent/role_agent.py：context → provider → parse → tools
AgentLoop（工具循环）   agent/agent_loop.py：请求 → 解析 → 工具回填 → 降级
叶子                    context / provider / store / hooks
管理                    RoleManager（open/close，从存档恢复、关闭归档）
```

- 历史使用中立 `HistoryEntry`：observation（感知事实，先记录并立即持久化）与
  dialogue（已提交台词）；LLM `Message` 由 contributor 在组装时渲染。
- `turn_count` 只数已提交的 dialogue 条目。
- 默认 contributor：系统指令 / 世界观 / 角色卡 / 秘密 / 静态目标 / 历史 / 游戏视图。
- `provider/`：MockProvider、OpenAICompatProvider、RetryingProvider。
- `store/`：RoleStore 协议 + JsonRoleStore（持久化 kind/payload/source_id/meta）。
- 卡更新只走 `Role.update_card` 白名单（id 不可变）；开放角色变量进入 `RoleCard.data`。
  默认组件 `card_updates` 直接调用角色方法，节点外壳不保留卡更新写入口。
  store 只存历史，卡字段的
  内存外持久化由游戏侧负责。可声明效果由 `EffectRegistry.schemas()` 提供提示词，
  解析走对应 `EffectCodec`；工具 schema 由 `ToolRegistry` 提供并跨工具循环保留。
- `RoleServices` 的配方在 Pipeline 组合根；Role 只在无服务时用空注册表兜底。
- 记忆/检索/摘要不在核心：`hooks/defaults/memory/` 是随框架提供的默认组件。

## 6. 插件层

### 6.1 三层入口

| 入口 | 位置 | 能改什么 |
|---|---|---|
| 接口层 API | `interfaces/api.py` | 入站 middleware/gate、出站动作闸门、只读事件订阅 |
| 表层 PluginAPI | `conversation/plugins/api.py` | 激活/顶替/调度 ORDER+READY/提交前/路由/effect/工具/动作注册与只读视图 |
| 角色钩子 API | `conversation/role/hooks/api.py` | contributor、带 RoleHookContext 的上下文/LLM/parse/tool 钩子 |

组/区域索引进 `inbound/groups.py`，不是插件；接口实现只 import 合同模块。

### 6.2 接缝（S1–S11）

> 接缝必须先于核心默认动作触发，插件才能拦截。

| 接缝 | 注册 API | 触发时机 | 默认 |
|---|---|---|---|
| S1 激活闸门 | `register_activation_policy` | 激活前 | 放行 |
| S2 initiate 闸门 | `register_initiate_policy` | 主动发起前 | 放行 |
| S3 调度排序 | `register_scheduler_order` | 派发前 ORDER | FIFO |
| S3 调度就绪 | `register_scheduler_readiness` | 派发前 READY | 全部就绪 |
| S4 effect handler | `register_effect` | receive_effect | 核心 3 kind（perceive/cancel/activate） |
| S5 路由中间件 | `register_route_middleware` | 投递前 | 原样 |
| S6 提交事实订阅 | `on_event(HistoryCommitted)` | 提交后 | — |
| S7 contributor/hooks | `RoleHookAPI` | 上下文/LLM/parse/tool | 默认 contributor |
| S8 能力注册 | `register_tool` / `register_action` | 装配 | 空 |
| S9 边变化订阅 | `on_event(EdgeChanged)` + `deliver_effect(cancel)` | 改边后 | 无 |
| S10 顶替策略 | `register_replace_policy` | 忙节点已批准激活时 | replace |
| S11 提交前策略 | `register_precommit_policy` | 模型生成后、写历史前 | 原样放行 |

另外：`PluginAPI.deliver_effect(effect)` 是插件做节点间影响的统一入口；
事件回调里派生后台工作用 `deliver_effect_later` / `spawn`，任务由 PluginHost
跟踪并纳入 `wait_idle`。工作元数据 `Effect.meta` / `TurnRequest.meta` 是不透明袋
（priority/depth/依赖/受众）。`register_effect(..., declarable=True)` 才会进入
LLM 输出 schema 与解析白名单；默认 False，核心与内部插件 kind 不可被模型声明。
可声明 effect 可附 `EffectCodec`，动作必须附 `ActionCodec`，工具可附参数 schema；
这些注册项拥有自己的字段形状，核心不再假设字符串字段。

### 6.3 默认组件

`conversation/plugins/defaults/`：

| 组件 | 关注点 |
|---|---|
| `default_actions` | 默认动作类型 Emote/MoveTo |
| `card_updates` | `update_card` 效果 → 角色域白名单更新 |
| `intake` | 激活裁决 + 忙时策略（覆盖常见 inbox/urgency/when_busy 语义） |
| `propagation` | 提交后沿边生成 speech effect |
| `ordering` | 因果 meta + READY/持留 + SerialRule 全局单飞 |
| `priority` | 调度排序 + 按请求等待时间增长的 aging |
| `audience` | 定向发言/私聊过滤（路由中间件） |
| `edge_permissions` | 通道 can_activate/visible + 改边取消 |
| `effect_guard` | 模型 effect 的 writes 限制 + 每回合 max_effects |
| `decision` | 判断器闸门（替换 intake 裁决） |

这里只放可注册的默认件或默认内容；组/区域索引在 `inbound/groups.py`。
角色钩子默认件：`conversation/role/hooks/defaults/memory/`。

组织原则：**正交原子 + 频率预设**；包含靠组合（intake 覆盖 inbox，
causal-propagation = propagation + ordering，serial ⊂ ordering），不写单体大插件。
audience 只过滤受众并标记 visible；edge_permissions 只解释通道权限；effect_guard
只约束带 origin_turn_id 的模型效果，可信游戏/插件 effect 默认 bypass。
边界示例：调度先后由 `ordering` 插件负责；多角色会议这种自定义入站事件 +
共享记录 + 业务发言顺序的流程由 `extension/meeting.py` 负责。

### 6.4 预设档位

`install_preset(preset=...)`：

- **minimal**：仅核心机制。
- **standard（默认）**：actions + card_updates + intake + propagation + audience + memory。
- **causal**：standard + ordering（因果依赖/就绪排序）。
- **full**：causal + edge_permissions + effect_guard。

ordering 与 priority 分别占用 READY 与 ORDER，可同时启用；逐项布尔开关可覆盖
预设。权限组件必须显式接收 `channel_permissions`，预设不建图、不从活角色隐式
推权限。游戏用 `ChannelPlan(topology, permissions)` 或 `ChannelPlan.from_cards(cards)`
绑定拓扑与权限；运行期改边仍走 `Pipeline.update_edge`。

## 7. extension

### 7.1 判据

`conversation/extension/` 与 runtime 同级，放**替换型、需要重构流程**的扩展类；
简单叠加仍用 plugins。判据只有一条：**是否需要替换流程，而不是给现有流程加规则/接缝。**

- 加规则：激活闸门、顶替策略、调度排序、路由过滤、effect handler、工具/动作、
  上下文/记忆钩子 → plugins / role hooks。
- 加会话协议：自定义输入事件、跨回合共享记录、阻塞式协调多个角色 → extension。
- 改执行骨架：换 turn 提交/交付顺序、输出网关、调度器结构、节点外壳 → extension。
- 顺序和因果始终属于插件层：`ordering` 的 `meta.depends_on` + READY/持留 + wake；
  不为“内部对话有先后”新开 extension 类。

### 7.2 可覆盖的骨架

| 骨架 | 默认 | 用途 |
|---|---|---|
| `_create_scheduler` | FIFO + N 槽 | 换队列/规则/槽位 |
| `_create_output_gateway` | 即时交付 + 补偿 | 换交付策略 |
| `_create_role_runtime` / `_role_runtime_class` | RoleRuntime | 换节点外壳 |
| `RoleRuntime._create_turn_runner` | TurnRunner | 换提交/交付顺序 |
| `TurnRunner._execute` | 提交/交付主体 | 覆盖单回合执行顺序（稳定入口是 `execute`） |
| `_route_effect` | 路由中间件 | 权限/改写/丢弃 |
| `_decide_activation` | S1/S2 闸门链 | 替换激活裁决 |
| `_decide_busy` | S10 顶替链 | 缓冲/顶替 |
| `_intent_kind_for` / `_trigger_for` | RoleRuntime 内联默认 | 自定义意图/触发载荷 |
| `_apply_effect` | 注册表分发 | 自定义 effect 语义 |
| `_after_commit` | 空 | 提交后编排（扩展钩子异常会被隔离） |

装配时由游戏/Pipeline 直接选择类：`Pipeline(..., runtime_cls=MeetingRuntime)`，
没有中央注册表，新增扩展只增文件。extension 只能 import 合同模块、runtime/scheduler
基类与 role 只读类型；runtime/plugins 永不 import extension（架构测试守护）。
不新增共享字段；扩展状态用 role_id/turn_id/(source,target) 侧表，或
`meta` / `payload` / `plugin_config` 开放袋。所有写入仍走 base 命令与 effect。

### 7.3 meeting 的定位

`conversation/extension/meeting.py` 同时包含：

- `MeetingRequest`：自定义入站事件；
- `MeetingRoleRuntime`：会议触发的激活/顶替放行与提交后记录；
- `MeetingRuntime`：按 `meeting_id` 隔离 transcript、串行执行会议、按参与者顺序
  逐个投递并生成下一位观察文本；会话结束清理侧表。

其中激活/顶替/记录本身可以写成 S1/S10 插件或 `HistoryCommitted` 订阅；真正需要
extension 的是“自定义输入协议 + 会话级共享记录 + 阻塞式顺序编排”的组合。
如果只需要 A→B→C 的发言顺序、不需要自定义输入和会话记录，使用
`propagation` + `ordering` 即可。

### 7.4 值得单开扩展类的场景

| 场景 | 替换点 | 说明 |
|---|---|---|
| 自定义输入协议/会话生命周期 | 自定义入站事件 + 侧表 + 节点/运行时子类 | 会议、审判、拍卖、谈判 |
| 替换回合执行顺序 | `TurnRunner._execute` | 提交、effect 投递、输出交付的先后 |
| 替换输出交付策略 | `OutputGateway` / `_create_output_gateway` | 流式、批量、多角色原子输出 |
| 替换调度器结构 | `_create_scheduler` | 动态槽位/lane，而不是只换排序规则 |
| 多角色原子提交/群组事务 | `TurnRunner` / `ConversationRuntime` | 全成或全败的跨角色提交 |
| 自定义节点状态机 | `RoleRuntime` 子类 / `_create_role_runtime` | 不能表达为侧表 + effect 的节点行为 |

extension 文件按“一个完整替换流程”组织，不按单个类组织；一个完整扩展可以包含
DTO + 节点子类 + 运行时子类。更完整的设计依据和候选说明见 `PLAN.md` 的 extension 章节。

## 8. 目录结构

```text
conversation/            对话核心
  types.py               类型枢纽
  actions.py             Say + ActionCodec + 动作注册表
  turn_events.py         观测事件 schema
  events.py              EventStream
  hook_bus.py            HookBus
  runtime/               执行机制包（实现，适配器/插件不可 import）
    runtime.py           唯一门面（event = 方法）
    role_runtime.py      节点动态外壳 + SlotState
    turn.py              回合执行器（TurnState + TurnRunner）
    output.py            TurnOutput/OutputSink/OutputGateway
    views.py             只读端口 + PluginViews
  graph/                 edges.py / topology.py（无消息层）
  scheduler/             rules.py（ORDER+READY）/ scheduler.py
  role/                  静态角色域
    role.py / types.py / profile.py / services.py / manager.py / protocols.py
    agent/               role_agent.py / agent_loop.py
    context/             builder.py / contributors.py / trigger.py
    provider/            base.py / mock.py / openai_compat.py / retry.py
    store/               contracts.py / json_store.py / json_file.py
    hooks/               api.py / role_hooks.py / defaults/memory/
  plugins/
    host.py / api.py / policy_chains.py / tool_registry.py / projection.py
    defaults/            default_actions / card_updates / intake / propagation /
                         ordering / priority / audience / edge_permissions /
                         effect_guard / decision
  extension/             复杂扩展类（与 runtime 同级）
    meeting.py           示例：MeetingRuntime / MeetingRoleRuntime / MeetingRequest

interfaces/              boundary.py / api.py / types.py
inbound/                 input_port.py / adapters.py / groups.py
outbound/                dispatcher.py / output_port.py
pipeline/                core.py / loader.py / presets.py / channels.py

tests/                   116 tests + 9 scenarios
  functional/            机制/合同/边界测试（architecture / runtime_integrity / …）
  scenarios/             场景脚本 + 验收断言（run_all / dialogue / village /
                         director / causal_propagation / memory / proactive /
                         greyhaven / greyhaven_chain / greyhaven_save）
  examples/              demo.py / plugins/ / saves/（运行产物）
  support/               夹具与游戏侧替身：assets / text_game / event_log / harness / roles
  content/               世界与角色卡 JSON：village / greyhaven
```

框架包直接位于仓库根（没有 `npc_agent/` 外层），import 形如
`from conversation.runtime import ConversationRuntime`；测试与样例一律走
`tests.*`（如 `python -m tests.examples.demo`）。

## 9. 常见扩展路径

| 想加什么 | 改哪里 |
|---|---|
| 新游戏输入适配 | `inbound/` 新增适配器 → `PerceivedEvent`；内容/新增变量放 payload，工作参数放 meta；不动 conversation |
| 新游戏输出适配 | 实现 `GameOutputPort.execute`；动作闸门由 outbound dispatcher 统一处理 |
| 温和接收 / 忙时策略 | 注册 S1 闸门 + S10 顶替策略（示例 `plugins/defaults/intake.py`） |
| 简单节点间交流 | 订阅 HistoryCommitted + `deliver_effect_later`（示例 `plugins/defaults/propagation.py`） |
| 多角色会议/议程/共享记录 | `conversation/extension/meeting.py` 这类替换型扩展 |
| 因果/先后/全局单飞 | 注册 SchedulerReadiness + wake（示例 `ordering.py`） |
| 优先级/aging | 注册 SchedulerOrder（示例 `priority.py`） |
| 定向发言/私聊 | audience 路由中间件；visible=False 由 propagation 渲染为“有人” |
| 通道权限 | ChannelPlan + edge_permissions；模型写权限/配额再加 effect_guard |
| 更新角色卡 | 投递 `update_card` effect（默认组件 `card_updates`） |
| 新角色上下文来源 | `RoleHookAPI.register_contributor` + `ContextContributor` |
| 新模型/存储 | 实现 `LLMProvider` / `RoleStore`，由 Pipeline 注入 |
| 新节点效果 kind | `register_effect(kind, handler, declarable=..., codec=...)`；语义与字段形状由插件解释 |
| 新调度策略 | 分别注册 scheduler ORDER 或 READY；两者可组合 |
| 提交前校验/改写 | `register_precommit_policy` 处理 `PreparedTurn` |
| 输入信号变换/过滤 | `InterfaceAPI.on_inbound_middleware` + `on_event_received` |
| 新记忆/检索/摘要 | hooks/contributor 扩展；默认 memory 子包 |
| 复杂替换/重构流程 | `conversation/extension/` 新增子类，装配时 `Pipeline(runtime_cls=...)` |

## 10. 运行与验证

```bash
python -m tests                                        # 全部 116（functional + scenarios）
python -m unittest discover -s tests -t .              # 同上
python -m unittest discover -s tests/functional -t .   # 仅机制/功能测试
python -m unittest discover -s tests/scenarios -t .    # 仅场景验收
python -m tests.scenarios.run_all                      # 9/9
python -m tests.examples.demo
python -m tests.examples.demo --plugin tests/examples/plugins/example_hooks.py
python -m tests.examples.demo --plugin tests/examples/plugins/role_guard.py
python -m tests.examples.demo --plugin tests/examples/plugins/group_router_plugin.py
python -m tests.examples.demo --plugin tests/examples/plugins/priority_scheduler.py
python -m tests.examples.demo --provider openai
```

真实模型使用环境变量 `NPC_LLM_BASE_URL` / `NPC_LLM_API_KEY` / `NPC_LLM_MODEL`。
改动后至少跑单测 + 场景；改 import 关系必须跑
`tests/functional/test_architecture.py`。

### 10.1 九个场景

| 场景 | 覆盖 |
|---|---|
| `dialogue` | 单角色对话 / 工具 / 存档 |
| `village` | 村庄广播 / 传播 / 并行 |
| `director` | A/B 多轮对话（因果传播驱动） |
| `causal_propagation` | 扇入 / 时间轴 / 死锁 / 配额 / 改图对账 |
| `memory` | 历史窗口 / contributor 注入知识 |
| `proactive` | 角色卡目标 / 人格自检闸门 |
| `greyhaven` | 第 1 幕：记忆 / 秘密门控 / 离屏信息 |
| `greyhaven_chain` | 9 角色五幕游戏导演（主路径 + 关键分支） |
| `greyhaven_save` | 组合存档（游戏状态 + 历史 + MemoryStore） |

### 10.2 灰港五幕验收

- 主路径结果：镇子得救、守夜灯重亮、镇长认罪、塞拉斯被制服、无死亡。
- 关键分支：不救莉亚 → 格伦战死且灯不亮；弱证据 → 玩家失去公信力；
  与塞拉斯交易 → 镇子不得救；承诺破裂 → 艾琳信任下降。
- `greyhaven_chain` 的真相/位置/关系/秘密/证据/分支/离屏事件/动作输出都在游戏侧。

## 11. 已知边界与路线

### 11.1 核心不做

- 节点间传播、因果顺序、全局单飞、同角色多请求/排队、优先级、定向发言：
  全部由插件组合实现（默认组件已给出）。
- 记忆/信念/关系/心情/检索/摘要/规划：role hooks 与游戏侧。
- 流式输出：当前按回合原子交付，没有半成品流协议。
- 插件热重载/依赖管理/沙箱、多场景管理、拓扑与记忆之外的通用持久化：
  按真实需求排期。

### 11.2 诚实边界

- 已交付输出、已执行的工具副作用不可撤回；核心只发补偿事实。
- `wait_idle` 等待“无运行中且无可派发请求”；被插件持留的排队不算忙。
- 卡更新作用于活角色且 id 不可变；store 只持久化历史（含观察条目）。
- 节点间传播默认关闭；装上 propagation 后才沿边交流。

### 11.3 后续方向

真实模型小样本验证、真实引擎接入、可选流式输出、原地 reload steer、通用持久化与
插件管理都尚未排期。设计依据、触发条件和候选 extension 场景见 `PLAN.md`。

## 12. 给下一次会话的接手清单

### 阅读顺序

1. 本文件（现状、规则、边界）。
2. `conversation/types.py` + conversation 根合同模块（层间数据长什么样）。
3. `PLAN.md`（设计依据、extension 判断、路线）。
4. `conversation/runtime/runtime.py`（唯一门面）。
5. `conversation/runtime/role_runtime.py`（节点外壳与完整性）。
6. `conversation/runtime/turn.py`（回合执行与提交）。
7. `conversation/plugins/defaults/`（intake / propagation / ordering）。
8. `conversation/extension/meeting.py`（复杂扩展与骨架的试点）。
9. `tests/scenarios/greyhaven_chain.py`（五幕游戏导演）。

### 动手前检查

- 先跑 `python -m tests` 与 `python -m tests.scenarios.run_all` 确认基线。
- 任何 import 关系调整后跑 `tests/functional/test_architecture.py`。
- 适配器只 import 合同模块（types/actions/turn_events/events/hook_bus），不
  import 实现模块；合同模块不得 import 子域或实现（纯类型导入用 TYPE_CHECKING）。
- 不把记忆/因果/传播/卡更新等语义塞回核心；走接缝与插件。
- 核心 effect kind 只保留 perceive/cancel/activate；内容分类不进核心（kind 是
  开放字符串，回合意图用显式 intent）。
- 插件注册的 effect 默认仅供内部使用；只有显式 `declarable=True` 才进入 LLM
  输出 schema。
- extension 只增文件、不改 runtime/graph/role；需要新骨架钩子时按框架演进处理。
- `ordering` / `priority` 分别只注册 READY / ORDER，可以同时启用。
- 不引入向后兼容层；直接改到最新设计并同步 tests/docs。
- 真实模型密钥只走环境变量。

**版本演进摘要**见 `PLAN.md` 附录 A。
