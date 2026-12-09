# npc-agent 设计依据与路线图（v0.95.0，含后续规划）

> 状态：设计已实现。当前实现指南在 `AGENTS.md`，本文件不再是 v0.50 的分阶段实施规格。
> 它回答三个问题：**为什么核心只保留这些机制、什么时候该写插件或主体会话运行时、
> 接下来还准备做什么**。版本演进见附录 A。

## 0. 文档定位

| 文档 | 回答的问题 | 更新时机 |
|---|---|---|
| `AGENTS.md` | 现在是什么、入口在哪、改动要守什么规则 | 结构、合同、基线发生变化时 |
| `PLAN.md` | 为什么这样取舍、扩展边界、未排期方向、历史决策 | 设计原则、主体会话边界或路线变化时 |

发生冲突时按以下顺序取事实：**代码 → `AGENTS.md` → 本文件**。
本文件不重复 `AGENTS.md` 中的目录、字段清单和日常操作步骤。

## 1. 设计出发点

### 1.1 要解决的问题

0.45 之前的 runtime 把大量“作品语义”写进核心：flow/depth/epoch/barrier 时序机、
ActivationState 三态、urgency 四档、inbox 融合/重载/steer、按 flow 预算、
lane 票号机。结果是：

- 核心难以维护：机制与策略混在一起，每加一种玩法都要改 runtime；
- 插件难拦截：默认动作先于接缝发生，外部无法改变行为；
- 类型和状态重复：同一概念在合同、状态机、消息层各有一份。

0.50 起的方向是：**核心只做机制，语义全部交给插件组合；需要替换流程时由主体会话运行时承担。**

### 1.2 两条最高准则

1. **核心简单**：默认不判断语义、不传播、不排序、不记忆。核心只保证
   “中性信号 → 回合 → 输出”的机制与数据完整性。
2. **扩展不能更难**：核心简单不能以“插件插不进去”为代价。发现常见功能无法
   用插件实现时，先补**通用接缝**，而不是把语义写回核心。

### 1.3 责任阶梯

| 层 | 负责 | 不负责 |
|---|---|---|
| 核心机制 | 单票单回合、激活与工作需求、generation、FIFO+N 槽、effect 注册表、step 提交/交付、观测事实 | 判断谁该说话、传播、排序、记忆 |
| plugins | 给现有流程加规则或接缝：闸门、激活策略、调度规则、路由、effect handler、工具/动作 | 替换整个回合/输出/调度结构 |
| 主体会话运行时 | 与 runtime 齐平的完整会话协议（当前只有 `conversation/meeting/`）：输入协议、会话生命周期、回合顺序编排 | 用规则就能表达的先后/权限/传播 |
| role hooks | 角色内部上下文、LLM 请求、解析、工具钩子的增量逻辑 | 节点调度与拓扑 |
| inbound / outbound | 游戏输入输出适配与边界闸门 | 对话语义 |

这条阶梯是判断“代码放哪”的第一依据。新需求先分类：核心机制（不变量、合同、
固定相位）、插件规则、role hook、主体会话协议、host 接入。以 SillyTavern
兼容性为例，角色卡/UI/账号/导演状态属于 host；lore、memory、RAG、regex 属于插件；
完整的多角色会议协议由 `conversation/meeting/` 承担，未来类似骨架替换需按框架演进批准。

### 1.4 非目标

- 不做消息去重、自动重试投递、全局因果排序器的内置实现；
- 不内置记忆/信念/关系/心情/检索/摘要/规划；
- 不追求任意版本兼容；
- 不把游戏世界模型搬进框架；世界真相、位置、证据、分支仍在游戏侧。
- 核心对话层不拥有世界存档格式、UI 审计、自然 floor 或共同认知算法；这些由外层
  host/adapter 或插件承担。各域（role/meeting）可用共享记录流记录并回放自己的
  操作事实，但世界真相与存档格式仍归游戏侧。

### 1.5 最简主体必须保留完整接缝

“核心最简”不是删除所有上下文与组合协议，而是只保留**不变量、固定相位、稳定合同和可组合注册点**。
0.69 据此补齐四类通用能力：

1. **决策上下文**：激活、工作需求、角色钩子拿到显式角色/回合身份；插件可查询历史、
   当前请求与角色已知游戏视图，不必用闭包或私有字段拼状态。
2. **数据形状归注册项**：Action、可声明 Effect、Tool 各自拥有 codec/schema；
   核心不替插件猜字段类型，也不限制为字符串。
3. **正交组合**：调度 ORDER 与 READY 分开注册，由 `CompositeRule` 组合；
   因果、优先级、全局单飞不再争抢一个全局规则槽。
4. **完整边界**：所有 submit 信号可过输入 middleware/gate；模型生成后、提交前
   允许 `PreparedStep` 策略改写或拒绝；tools 只读，游戏状态变更统一走 actions。

这些是机制和合同，不是游戏语义。RoleAgent/agent loop 的可替换工厂仍待单独讨论，
本轮不引入该 role 执行引擎变体。

### 1.6 0.70 合同收敛

0.70 进一步区分**稳定机制字段**与**开放内容**：角色 id、投递、回合身份等直接
声明；游戏新增信息进入 `Effect.data`，角色新增变量进入 `RoleCard.data`。
持久历史不再提前变成 LLM 的 user/assistant 文本，而是保存中立 `HistoryEntry`，
由上下文 contributor 决定如何渲染。Effect 只保留来源、目标、kind、控制字段和
开放 data/meta，不再同时携带 event/text 等重复内容快捷字段。

提交前审计补上三个完整性缺口：Effect handler 异常在节点入口隔离为拒绝回执，
不再截断已提交回合的输出；角色 transform 钩子始终保留 `(context, payload)` 链式
信封，插件可真正改写载荷；内容加载器正确合并显式 `RoleCard.data` 与未知顶层字段。

### 1.7 role 子包按中心文件组织

role 层不是 runtime 的插件集合，而是完整 agent 管理能力。每个子包保留一个中心文件
（如 `context/builder.py`、`agent/role_agent.py`），只定义固定相位、窄能力端口和结果
校验；具体功能按文件或子目录围绕中心实现。能力默认关闭、显式注入，模块专属功能
优先扩展现有接口属性或中心类，不为每个策略新增 Protocol 类型。hooks 只保留通用
注册与相位总线，不设置 `hooks/defaults` 功能仓库。

### 1.8 外层只标准化连接，不标准化游戏语义

里层稳定后，外层第一步只引入五个稳定合同：

- `GameAdapter`：角色视图读取与动作执行的最小必需能力；
- `AdapterLifecycle`：可选的启动与停止；
- `AudienceResolver`：受众提示到角色 id 的解析；
- `ActionResult`：动作执行的结构化回执，外部句柄与数据进入 `ActionExecuted`；
- `GameStatePort`：可选的游戏状态导入导出，不规定具体存档格式。

`GameSession` 作为游戏接入门面，统一编排 `EngineEvent → InputAdapter → Pipeline`，
但 `Pipeline` 仍是内部组合根。`build_game_session` 提供常规装配入口，demo 已迁移为
`GameSession + TextGameAdapter`，预设资源由会话停止时统一关闭。`GameSession.events`
只暴露 `EventStreamView` 订阅表面，广播仍由内部组合根持有。外层不引入通用事件
分类、动作枚举或世界模型；游戏内容继续进入开放 payload，动作形状继续由 ActionCodec
拥有。`HeadlessGameAdapter` 已通过完整会话验证：装配、打开角色、引擎事件、回合、
动作输出与状态导入导出均不依赖控制台。异步适配器与组合存档格式仍留待后续步骤。

### 1.9 0.75 两层结果边界

模型输出先进入 Role，不等于 Role 可以直接写历史或执行动作。RoleAgent 先用
`ResponseParser` 处理格式与工具循环，再由 `ResultRouter` 决定两类产物：Role 本地
修改形成 `RolePatch`，外部命令形成 `StepCommands`，二者共同组成 `StepProduct`。
Runtime 在提交前解析动作/效果，调用 `Role.apply_patch` 原子提交本地补丁，然后才交付外部
命令。这样历史属于 Role、输出属于 Runtime、取消与提交时机仍由 Runtime 统一控制；
新增模型格式只改 ResponseParser，新增本地状态只注册 RoleUpdate，新增对外命令沿用
Action/Effect 注册项，不需要继续扩展核心 if/elif 或混合输出桶。

## 2. 核心模型与不变量

### 2.1 六条 invariant

| Invariant | 含义 | 为什么必须在核心 |
|---|---|---|
| 游戏权威 | 节点知道什么、何时被告知，全由游戏决定 | 框架不能替游戏判断“谁应该听到/看到” |
| 信息与工作分离 | 感知到达即记录；是否开工是另一个决定 | 中止/取消不能丢信息，观察必须住在历史里 |
| 单票单回合 | 一个节点最多一张在途取餐票 + 一个活跃 Turn；忙时新激活只能换票或成为唯一 pending | 避免同角色并发回合破坏历史与提交顺序 |
| 并行默认 | 一条输入激活多个节点时各自独立、并行执行，上限 N 槽 | 节点之间默认不串行、不互相等待 |
| FIFO 调度 | 一条全局等待队列 + N 个匿名执行槽，默认先到先得 | 提供无策略的公平基线；排序/持留交给规则 |
| effect 唯一改节点通道 | 节点只有 `receive_effect` 入口，注册表分发 | 保证并发下 last-wins 与槽位不被旁路修改 |

框架不保证“消息不重复、不丢失、按业务语义排序”；这些由游戏的建图、输入设计
和插件规则负责。

### 2.2 event / effect / action / tool / history

| 概念 | 边界 | 设计理由 |
|---|---|---|
| event | runtime 门面方法；改 runtime 自身或生成 effect | 不需要 Event 类；结构修改与节点修改分离 |
| effect | 改节点的唯一命令；来源可以是游戏、runtime、插件或节点响应 | 所有写路径统一，注册表可扩展，提交顺序可控 |
| turn | 一个节点从触发到提交的一次工作 | 调度、历史、输出都围绕它计算；它不是一个持久类 |
| action / Say | 交给游戏执行的输出；`Say` 是文本通道，动作形状由装配方注册 | 输出必须经过 outbound 闸门，不能让模型直接驱动游戏 |
| tool | 回合内 LLM 调用的只读能力；执行在 role 域 | 结果回填模型；None 视为空观察，状态变更走 action |
| record / history / LLM message | `Record(seq,kind,data)` 是权威记录；`HistoryEntry` 是角色知识投影；`Message` 只服务模型请求 | Store 不解释内容；投影按 watermark 重建，渲染权归 contributor |

为什么 graph 只有边、节点不知道拓扑：角色输出后是否需要传播、传播给谁，由 graph 的
routing/propagation 默认组件或游戏插件决定。节点只产生自己的响应；订阅
`TurnCompleted` 的 propagation 从实际执行的 `Say` 查 topology 并投递 speech effect，
routing 在投递前修改或过滤。这样核心不承担消息层，改图也不会直接改节点。

### 2.3 单票单回合、generation 与提交

核心完整性的设计组合：

1. **先记录后排队**：perceive handler 先写 observation 并立即持久化，再决定是否激活。
   中止、取消或激活拒绝只丢弃工作意图，不丢已到达信息。
2. **每节点串行**：`receive_effect` 用节点锁串行化，并发 effect last-wins。
3. **generation 失效**：换票/中止与新票 admit 时递增；提交前校验，旧 LLM 结果绝不提交。
4. **原子提交点**：RoleAgent 经 `ResultRouter` 产出 `StepProduct`，S11 可改写整个
   产品但不能改回合身份；Runtime 先解析 actions/effects，再由 `Role.apply_patch` 原子
   应用 RolePatch 并持久化 → 发 `RolePatchCommitted`（实际 patch/seq/trigger）；随后
   投递已解析 effects 并交付最终 GameResponse。保存失败时整体回滚且不发布提交事实。
   提交后只能补偿，不能撤回。
5. **回执落地**：被中止/取消的请求以 None 结束，不悬空。
6. **快照读**：上下文读历史快照，构建期间新观察不会插入正在组装的上下文。
7. **可信投递回执**：`deliver_effect` 返回 `EffectReceipt`；路由用 `EffectDrop` 保留
   拒绝原因。受理不等于开工，也不等于模型输出一定产生回合。

这些机制缺一不可；插件可以在其上增加缓冲、依赖、权限，但不能绕过。

### 2.4 输出与补偿

- 回合提交即交付，先完成先输出，不按批次打包。
- 空输出跳过交付，但仍发 `TurnCompleted`。
- 文本可按提交前增量呈现（`stream_say`），动作、效果与角色补丁仍在完整回合
  原子提交；工具启用时文本也缓冲到完整响应。
- 已交付输出不可撤回。核心只发 `CompensationNeeded`：`output_failed`、
  `close_postcommit`。tools 只读，不进入工具副作用补偿链；补偿是游戏/插件责任。

## 3. 插件与主体会话协议边界

### 3.1 插件：给现有流程加规则

插件应保持**正交原子**，常见组合通过预设叠加，不写单体大插件：

- 激活裁决（含忙时软/硬需求）→ `activation`；
- 提交后沿边传播 → Graph 调用 `graph/propagation.py` 生成并分发，routing 负责逐边修改；
- 定向发言、通道权限、可见性 → `graph/routing.py`；
- 边增删与结构 → `graph/edges.py` / `topology.py`；
- 因果依赖 + 就绪/持留 → `scheduler/causal.py`；
- 调度排序 + 按请求等待时间增长的 aging → `scheduler/priority.py`；
- 全局单飞 → `scheduler/serial.py`；
- 安装入口统一在 `scheduler/rules.py`，由 `Scheduler` 在内部组合 ORDER/READY；
- 模型效果 writes 限制与每回合配额 → `effect_guard`；
- 卡更新 → `card_updates`；
- 动作类型 → `default_actions`。

这些默认实现按功能归属放置，不集中在 `plugins/defaults`：activation（决策主流程 +
默认环境策略 + 阈值策略 + 角色级绑定）在 `conversation/activation/`，通信层由
`conversation/graph/graph.py` 的 `Graph` 门面统一持有（内部为 routing / propagation /
topology / edges），会话私有子图在 `conversation/graph/subgraph.py`，多角色调度在
`conversation/scheduler/causal.py` / `priority.py` / `serial.py`，default_actions
在 `conversation/actions.py`，card_updates/effect_guard 在 `conversation/effects.py`；
`conversation/plugins/` 只保留 PluginHost/API/precommit；工具注册表实现
统一在 `conversation/role/agent/tools.py`；插件只读投影在
`conversation/runtime/views.py`，不存放当前项目实例。

组合关系靠预设表达：`causal = standard + causal`，
`full = causal + edge_permissions + effect_guard`。ORDER 与 READY 是独立接缝，
`priority` 与 `causal` 可同时启用。`ChannelPlan` 只记录纯边/权限数据，实际建图
通过 runtime 的 `update_edge` 完成；`install_preset` 通过 runtime 安装组件，
不直接持有 graph/activation/scheduler 实现，不建图、不从活角色隐式推权限，
权限组件缺少 `channel_permissions` 时直接报错。

**顺序和因果属于可选的调度层。** `causal` 提供 `meta.depends_on`、`is_ready`、
`RolePatchCommitted` 后 `wake()` 与可选的 `SerialRule` 全局单飞；单角色不创建它，
MeetingRuntime 原生启用。不需要为“内部对话有先后”新增独立会话包。旧批次 barrier
没有恢复，因为全局单飞已经覆盖“不并行”这一默认需求，批次内并行应由真正的会话协议
或调度扩展定义。

### 3.2 主体会话协议：meeting

判据只有一条：**是否需要替换或编排一个完整会话流程，而不是给现有流程加规则或接缝。**
`conversation/meeting/` 与 `conversation/runtime/` 齐平，是当前唯一的主体会话协议；
它不放在可插拔扩展目录，也不作为通用扩展机制。简单、可叠加的新能力仍写 plugins；
未来出现第二类完整协议时，先评估 plugins 与 meeting policy 能否表达，确需新骨架时
按框架演进新增独立主体包，不恢复 `conversation/extension/`。

完整会话流程通常需要同时组合：自定义入站事件、跨回合共享记录、角色预约与话轮、
会话私有边/受众，以及和 runtime 一致的提交/取消/恢复边界。当前替换点包括：

| 场景 | 替换/组合点 | 说明 |
|---|---|---|
| 自定义输入协议与会话生命周期 | 自定义入站事件 + 侧表 + `RoleRuntime` / `SingleRuntime` 子类 | 会议、审判、拍卖、谈判：输入不是普通感知，且需要会话级共享记录 |
| 替换回合执行顺序 | `Turn.execute` / `_run` | 改变提交、effect 投递、输出交付的先后；稳定入口仍是 `execute` |
| 替换输出交付策略 | `OutputGateway` / `_create_output_gateway` | 流式输出、批量交付、多角色原子输出 |
| 替换调度器结构 | `_create_scheduler` | 动态槽位、lane、资源池；不是只换一条 `SchedulerRule` |
| 多角色原子提交/群组事务 | `Turn` / `SingleRuntime` | 多个角色的回合必须全成或全败 |
| 自定义节点状态机 | `RoleRuntime` 子类 / `_create_role_runtime` | 节点需要插件侧表难以承载的状态与决策顺序 |

主体会话包以“一个完整会话流程”为组织单位，不按单个类组织：可以包含 DTO + 私有状态
+ 路由 + 策略 + 运行时子类；简单流程仍是 plugins，复杂流程可以是包。

> 当前没有通用 `ConversationScope` 或 rule_based 预设。meeting 是唯一完整协议，
> 尚未出现第二个真实消费者；在此之前不提前提炼通用抽象。

### 3.3 meeting 的定位

`conversation/meeting/` 是当前完整的多角色会话协议包：

- `meeting_types.py`：请求、限制、结构化 act、快照与事件（纯数据合同）；
- `meeting_policy.py`：MeetingPolicy 合同与默认策略，eligibility、floor 与策略结果校验；
- `meeting_scope.py`：MeetingScope（单场私有状态/轮次/acts/当前话轮/`GraphScope`
  会话子图）、MeetingSessions（活动索引/角色预约/成员增删）与 SessionBoundary
  （私有边/audience/visibility 路由边界/跨会话隔离/私有任务静音）；
- `meeting_record.py`：Act 投影与 MeetingRecorder（Act 事件桥、meeting_* 持久化、
  按 meeting_id 重放快照）；
- `meeting_runtime.py`：MeetingRuntime 编排生命周期、floor、取消、成员/边外界接口、
  终态与快照，并在权威点委托 recorder 落记录。

MeetingRuntime 继承 SingleRuntime，不修改单票单回合不变量。每个角色同一时刻只属于
一个 session；session 内部串行，不同 session 可并行。角色仍只用 Effect 交流，
session 内默认完全连接；角色不能改边或改成员，只有外界通过 runtime 的
`cut_meeting_edge` / `restore_meeting_edge` / `join_meeting` / `leave_meeting` 修改。
加入成员受 `max_members`、空闲与预约约束，当前发言成员不能退出，终态会议拒绝修改。

MeetingRuntime 通过 runtime 的 `set_scheduler_base_components` 把 `CausalPolicy` 的
READY 与 `AgingRule` 的 ORDER 组合成 `Scheduler` 基础规则，不再需要
`install_meeting_scheduling`。CausalGuard 拒绝因果环，
依赖中止后既有工作保持持留，新依赖以 `dependency_aborted` 拒绝。`SpeechPropagation`
跳过 meeting_id 提交，避免全局拓扑重复传播。MeetingAct
同时记录 say/actions，默认 floor 优先点名候选；活动快照与 `MeetingTurnStarted` 暴露
当前话轮、剩余时间和会话边。audience/visibility 既约束 runtime 投影 Act，也约束当前
话轮角色 Effect；输出 adapter/UI 的展示与审计仍由外层负责。

当前未实现会议 Turn 与私有单角色 Turn 的真正并行；这需要单角色核心演进，必须单独
批准。通用 `ConversationScope`、插件自定义入站与 `rule_based` 预设仍保留在 5.2.2；
等 manual floor 成为第二个真实消费者后再提炼，避免提前抽象。

### 3.4 不应新增主体会话包的场景

- 只做顺序/因果/优先级：`scheduler/causal.py` / `priority.py` / `serial.py`；
- 只做定向发言/通道权限/可见性：`graph/routing.py`；
  只做模型效果写权限：`effect_guard`；
- 只做简单节点间传播：`graph/propagation.py`；
- 只做激活判断/温和接收：`activation` 插件；
- 只做记忆/检索/摘要/关系：hooks 或自定义 contributor；框架不内置实现；
- 只做规则化发言、共享记录、顺序或终止条件：先评估 `conversation/meeting/`
  的 `MeetingPolicy` 或 plugins；
- 只注册工具/动作/effect kind：`PluginAPI` 对应注册点。

### 3.5 meeting 约束

- 只能 import 合同模块、runtime/scheduler 包、graph 作用域与 role 只读类型；
  runtime/plugins 永不 import meeting（架构测试守护）。
- 不新增共享字段；扩展状态用 role_id/turn_id/(source,target) 侧表，或
  `meta` / `payload` / `configs` 开放袋。
- 所有写入仍走 base 命令与 effect；会议输入也走公共 `perceive_role`，不能绕过
  boundary gate 或路由中间件。扩展可以覆盖骨架，但不能成为新的写入旁路。
- 需要框架新增钩子时，那是一次基类演进，不属于扩展作者的自由修改。

## 4. 设计账本

### 4.1 已删除的机制及原因

| 已删除 | 原因 |
|---|---|
| flow / depth / epoch / barrier 时序机 | 因果是插件语义；核心不需要全局时序状态 |
| ActivationState 三态、urgency 四档 | 激活判断与紧急度属于插件；核心只需 Activation 与开放 payload |
| inbox / steer / reload / QueuePolicy | 同角色多请求与重载策略交给 activation/插件；核心单票单回合 + 软待定足够 |
| GraphMessage 与图消息层 | 边是纯通道；传播由 graph/propagation 的默认组件订阅提交事实后投递 effect |
| lane 票号机、per-role lane | 一条 FIFO + N 匿名槽即可表达默认并行与公平 |
| cascade 总预算、每角色发言配额 | 单链深度由 SpeechPropagation.max_depth 限制；扇出总量与角色配额交给插件，不在核心恢复 |
| StartMode 与 start_mode 持久化 | 主动发起保留为带目标文本的普通感知；可持久化启动模式删除，关闭/取消/闸门已覆盖生命周期 |
| PatchRole / apply_internal_effect / reconcile policy | 卡更新走 update_card effect，节点写走 deliver_effect，改边取消由 graph/routing 处理 |
| RoleView.last_active_at/start_mode 等宽字段 | 公开视图收缩为 card/configs/speech_count/last_seq，history/records 按 RoleViewOptions 读取；插件需要额外状态时订阅事件自建侧表 |
| graph builder 接缝 | 拓扑边由游戏/装配方静态建立；节点输出后的传播由插件负责 |
| translate 模块 | 两个默认翻译函数适合内联为 RoleRuntime 钩子，不再保留独立层 |
| 直接改节点的旁路 API | effect 是唯一节点写通道；插件使用只读投影 + deliver_effect |
| 固定输入内容信封 | kind/description 曾迫使游戏先压成文本；现在内容与新增变量进入开放 payload |
| 历史与 LLM 消息共用模型 | user/assistant/kind/meta 曾提前决定渲染；现在 HistoryEntry 与 Message 分离 |
| Effect 的重复内容字段 | event/text 与 data/payload 重复；现在 handler 只解释开放 data |
| contributor 专属核心策略 | include_secrets/goals/game_view 曾绑死默认来源；现在来源开关走 allowed_sources，参数走 options |
| 过宽的游戏输入端口 | 世界状态读取保持可选；廉价状态更新旁路已删除，外部输入统一为 Effect |

### 4.2 保留的机制及原因

| 保留 | 原因 |
|---|---|
| EffectRegistry 与 `declarable` | 语义 kind 可扩展，同时防止模型越权声明内部效果 |
| S1 激活策略与工作需求 | 插件必须先于默认动作拦截，才能覆盖温和接收/拒绝/延迟；全局硬闸门之后执行角色级策略，未覆盖角色使用默认策略，忙时 AUTO 软待定、FORCE 硬待定 |
| SchedulerRule 的 ORDER + READY | 排序与持留是同一调度面的两个正交规则 |
| generation 与单票单回合 | 数据完整性与并发正确性的最小集合 |
| 先记录后排队 | 保证中止/取消不丢信息，软 steer 免费获得 |
| 原子输出与补偿事实 | 诚实处理不可撤回副作用，不假装能回滚 |
| EventStream 观测事实 | 插件、日志、场景测试共享同一套可订阅事实 |
| RoleView / RoleRuntimeView | 跨层只读边界由投影与访问控制保证 |

### 4.3 保留的可选缺口

- **原地 reload steer**：保留调度许可并灌入在途 LLM。当前软 steer
  （AUTO 软待定 + 观察入历史）已覆盖常见需求，原地 reload 是可选接缝，不默认实现。
- **流式输出**：say 的提交前增量呈现已在输出层落地，动作/效果仍按回合原子交付。
  每个 step 的台词独立流出并随该 step 提交；工具轮的台词也是真实输出。
  更复杂的候选/批量流式交付仍属于 output gateway 子类，并继续遵守
  “已发文本不可撤回”的补偿边界。

跨层插件组合、会话协议、异步/带位置上下文、utility inference 等已识别的通用
缺口见 5.2；它们不改变上面的删除/保留结论，也不把新语义写回核心。

## 5. 路线图

> 5.2 是当前架构计划；5.3 是 SillyTavern 设计借鉴与兼容性压力测试；5.4 是历史
> 参考 backlog 与 2026-12-09 四库扫描补充，非承诺；5.5/5.6 是验证欠账与非目标。

### 5.1 近期验证

| 方向 | 目标 | 开始条件 |
|---|---|---|
| 真实模型小样本 | 用环境变量接入真实 provider，验证秘密门控、动作输出、承诺破裂拒绝 | 有可用的模型端点与稳定提示词 |
| 真实引擎接入 | 把 `GameInputPort` / `GameOutputPort` 接到真实游戏事件循环 | 有最小可回放的游戏场景 |
| 场景扩展 | 增加更多 authored scenarios，覆盖插件组合和主体会话候选 | 新功能进入默认栈或骨架变更时 |

### 5.2 下一阶段架构计划（v0.72+）

目标：让新玩法尽量以“插件 + host adapter”落地；只有替换 turn/commit/output/
调度骨架时才新增主体会话包或按框架演进扩展 runtime。每项先做最小验证，同一类需求
第二次出现再升级为正式合同。

先按 1.3 判定归属：角色卡/UI/账号/导演状态属于 host；lore/memory/RAG/regex 属于
插件；流式/多角色原子提交等骨架替换按框架演进处理，当前只有 meeting。

#### 5.2.1 跨层插件组合（P0）

问题：loader 一个 `PLUGIN_KIND` 只给一个 API；跨 surface/role 的功能只能拆插件
或写主体会话包。

决策：先用显式 PluginBundle 组合公开 API，不引入完整插件依赖框架；同一类 bundle
第二次出现时，再评估是否升级 manifest/capability。

策略：

- 在 `pipeline/` 增加 bundle 辅助（或复用 `PresetStack` 模式）：同时创建 surface/
  role API，统一 setup/teardown；setup 失败回滚，close 逆序。
- bundle 只接收公开 API/Protocol，不 import role 实现，不持有 `Role` 对象。
- 用“lorebook + `RolePatchCommitted` 订阅 + 插件状态”作为第一个验收 bundle。

验收：一个 bundle 同时注册 role contributor 与 surface 订阅；关闭后全部撤销；
架构测试通过。

不做：插件依赖解析、沙箱、热重载；等真实插件生态需要时再排期。

#### 5.2.2 ConversationScope 与交流协议（P0，通用接缝仍待提炼）

> v0.77 已用 `conversation/meeting/` 完成具体会议协议验证：角色预约、成员
> 加入退出、结构化 act、会话私有边、eligibility/floor、audience/visibility、因果与终止
> 均在 meeting/plugins 内完成。通用 `ConversationScope`、插件自定义入站和
> `rule_based` 预设尚未实现；等 manual floor 成为第二个真实消费者后再提炼。

问题：scheduler 只回答何时执行，不回答谁在跟谁说话、共享记录、floor、场景生命
周期；meeting 因此作为主体会话包存在。

决策：补通用会话协议接缝，不新增第三层，不把群聊/会议语义写进 runtime。三种交流
方式作为同一套策略的预设：

- `independent`：无共享协议，游戏/插件逐个激活（当前 runtime）；
- `rule_based`：规则化 floor/order/record/termination（meeting/群聊/审判/拍卖的组合）；
- `host_scripted`：游戏或玩家逐步指定下一位发言者（manual floor）。

规则化 floor 可以借用 ST 的启发式：NATURAL（提及 + talkativeness + 不连续
自说）、LIST（全员顺序）、POOLED（自上次用户发言后未说话者优先）、MANUAL
（host 指定）；muted、self-response、queue 都只是策略参数，不进核心。

策略：

- 先用 `meta["conversation_id"]` 作为稳定键贯穿 Effect/AdmissionTicket/RolePatchCommitted/
  HistoryEntry；若第二个协议仍需要，再提升为显式字段。
- `PluginAPI` 增加受控的自定义入站注册（带 teardown），允许插件定义 MeetingRequest/
  BeatRequest 这类输入；仍走 boundary gate/middleware。
- 共享记录/会话状态由协议插件或 host 持有；核心不存 transcript。需要持久化时由
  插件 store 或 `GameStatePort` 负责。共享记录不是 per-role history 的替代：
  role history 保存“我知道什么”，ConversationScope 保存“这场对话共同记录了什么”；
  协议插件决定如何投影，核心不合并两者。
- floor 是可选策略，不能改变“并行默认”；只有协议明确要求时才串行/单飞。
- 用现有 S1/S3/S6 实现 floor/activation/order/提交后记录；新增一个参考
  `conversation_floor` 插件或 bundle，验证三种预设。
- 提炼 meeting 的 speaker selection/record/termination 策略；试点通过后 meeting 降为
  `rule_based` 协议示例，主体会话包只保留真正的骨架替换。

验收：meeting 场景在不写 runtime 子类的情况下运行；group/round-robin/host-scripted
至少各一个场景；关闭后无残留订阅。

不做：核心内置群聊/共享 transcript/固定发言顺序；多角色原子提交仍属于主体会话包或未来框架演进。

#### 5.2.2.1 对话层收尾审计（v0.77）

v0.77 对单角色与多角色做了一次分项审计，结论是对话层只保留“组织对话”的职责：

| 范围 | 当前拥有的能力 | 边界 |
|---|---|---|
| SingleRuntime | Effect 投递、准入账本、FIFO+N 调度、Turn 生命周期、原子提交、输出补偿、只读查询 | 不判断语义、不记忆、不持久化世界 |
| MeetingRuntime | session、成员预约、私有图、floor、结构化 Act、audience/visibility、终止、取消、成员/边外界接口 | 不拥有世界真相、UI、存档格式、自然语言策略 |
| 默认组件 / plugins | 激活（软/硬需求）、路由、因果/优先级、传播、权限、工具/动作 | 不替换执行骨架 |
| 外层 host/adapter | 游戏状态、剧情分支、输出展示、会话存档/回放、真实模型与引擎接入 | 不绕过 Effect 直接改节点 |

本轮修复的审计问题：

- `ResponseParsed` / `TurnCompleted` 改为深拷贝事件载荷，观察者不能改写最终输出；
- `TurnCompleted` 在输出交付与 `total_ms` 计算后发布，指标完整；
- 原生工具调用支持“文本 + tool calls”，文本保留为 say；
- HookBus 发行时使用注册快照，退订/新订阅不改变当前事件；
- CausalGuard 区分提交与中止：中止依赖不会错误放行，新依赖以 `dependency_aborted` 拒绝；
- meeting 的 audience/visibility 成为当前话轮角色 Effect 的路由边界；
- join 校验 `max_members`，终态会议拒绝成员/边修改；
- meeting 快照与 Act 事件深拷贝，嵌套 actions 不污染终态记录。

仍未做且不应继续塞进核心对话层：世界存档格式、自然 floor、共同认知/承诺算法、
UI 审计、真实模型压力验证。会议转录的记录与回放已由 MeetingRecorder 在共享记录流上
落地（域 recorder，不是核心语义）；会议与私有任务真正并行涉及单角色核心演进，保持 deferred。

#### 5.2.3 上下文组合（P1，按需）

问题：contributor 同步、只有 tier、字符预算；RAG/深度注入/多模型预算会撞墙。

决策：保留现有 ContextBuilder/Compactor 骨架，按真实需求分三步补，不一次性重写。
ContextPlan 至少覆盖：source catalog（id/tier/默认预算）、per-role plan（启用/顺序/
position/depth/role/参数）、mandatory/optional/control 分层、history 从新到旧预算、
itemization（source/token/dropped/hash）。Prompt Manager 的 identifier、顺序、
每角色覆盖、注入位置和逐项统计都落在这里。

策略：

1. 异步 source：允许 contributor 的异步 prepare/render，带 timeout/abort；慢来源
   不得无限阻塞回合。
2. 位置：`ContextBlock`/plan 增加 position/depth/role 或命名槽；tier 继续作为缓存
   稳定性排序。
3. 预算：增加 TokenCounter/ModelProfile 与 `max_prompt_tokens`；默认预算只在有
   profile 或显式策略时启用，不硬编码魔法数字；可选 per-source token/dropped 报告。
4. 缓存约束：静态卡/世界观放 STATIC；动态 lore 放 SLOW/VOLATILE；不要在静态前缀
   放时间戳/随机数，不要从头部截断历史；多角色场景按 role 维护独立缓存前缀/桶，
   用 block hash 和 provider usage 观测命中。

触发：RAG/远程记忆、ST 式 depth 注入、多模型 token 预算、逐块观测。

验收：一个异步检索 source + 一个 depth 注入 source + token 预算测试；缺 profile 时
明确回退字符预算。

不做：把 lore/memory/RAG 语义写进 context 核心；compactor 仍由角色策略/装配方选择。

#### 5.2.4 暂缓的通用能力（记录触发条件）

| 能力 | 暂缓原因 | 触发条件 | 归属 |
|---|---|---|---|
| UtilityInference / Embedding | 当前没有插件需要；但会是摘要/RAG/分类的通用入口 | 第一个需要 LLM/embedding 的 role 插件 | provider + 插件 capability |
| PluginStateStore | 插件可自管派生存储（外部 store 模式） | 两个以上插件需要持久派生状态 | role/plugin infra |
| Output gateway（流式/候选） | 原子输出是当前 invariant | 真实游戏需要流式/多候选 | runtime 子类或通用 output 接缝 |
| Plugin manifest / 依赖 / 命名空间 | bundle 先用着 | 跨层插件重复出现/第三方插件增多 | 插件 loader |
| TavernCard 导入 / 角色书 | 是 host 内容适配，不是核心 | 做 SillyTavern 兼容性验证时 | host adapter + lorebook 插件 |

> 记录“暂缓”不是“永不”。触发条件出现时补通用接缝，不能让插件各自绕过
> provider/role API。

### 5.3 SillyTavern 设计借鉴与兼容性压力测试（不迁移）

目标不是复刻 ST，而是提取可迁移设计，并用它的功能检验“零核心改动”：

- 角色卡/角色书 → host 导入器 + role contributor；`first_mes` 用 `RecordStore.append("msg_append", ...)`
  预置或由 contributor 渲染；
- World Info → role lorebook 插件（常量/关键词/递归/预算/位置）；
- 记忆摘要/向量 RAG → role 插件；需要时再补 5.2.4 的 UtilityInference；
- 群聊/会议 → 5.2.2 的 `rule_based` 协议预设；
- Prompt Manager/预算 → 5.2.3 的 context plan；
- 流式/swipe → output 接缝，不进核心。

#### 5.3.1 可迁移设计清单

| ST 设计 | 值得保留的部分 | 迁移落点 | 归属 |
|---|---|---|---|
| 角色卡 V2/V3 + character_book | PNG `chara`/`ccv3`、description/personality/scenario/first_mes/alternate_greetings/group_only_greetings/mes_example/system_prompt/post_history/creator_notes/extensions、character_book | host importer 映射 `RoleCard.persona/data` 与 `configs`；greeting 用 `RecordStore` 预置；examples 用 contributor；book 交给 lorebook | host + role contributor |
| World Info | 常量、关键词/次级关键词逻辑、概率、分组评分、递归、sticky/cooldown/delay、扫描来源、角色/标签过滤、min activations、预算、插入策略、position/depth/outlet、装饰器 | role/context 的 lorebook 功能包；条目配置放 `configs` | role 插件 |
| Prompt Manager | identifier、顺序、role、注入 depth、每角色覆盖、Author's Note/depth prompt、mandatory/optional/control 分层、逐项统计 | ContextPlan + ContextBlock；per-role plan；见 5.2.3 | role/context |
| Memory summary | 摘要作为带来源的持久记录、上下文变化失效、独立摘要源、间隔/词数触发 | 外部 role 插件的 summary 记录；summary 只是派生视图 | role 插件 |
| Vector RAG | 消息 hash 增量索引、递归切块、按聊天/文件分 collection、top-k/阈值、注入模板、Data Bank 分离 | 外部 role 插件的 retrieval；episodic 与 document 分开；按 role 做知识边界 | role 插件 |
| Regex / macros | placement（input/output/reasoning/prompt）、depth、per-character、宏替换 | text transform 插件 + context 预处理；输出改写走 precommit | role 插件 |
| Group floor | NATURAL（提及+talkativeness）、LIST、POOLED（公平）、MANUAL、muted/self-response/queue | 5.2.2 的 `rule_based` 协议策略 | conversation 插件 |
| Swipes / streaming | 候选集与 generation 元数据、流式增量、abort/finalize | output gateway 子类；不默认进核心 | deferred / runtime 演进 |
| Expressions / caption / TTS | 情绪立绘映射、多模态输出 | action/effect 或 output 插件；需要分类时走 5.2.4 UtilityInference | deferred/plugin |

这张表是设计借鉴目录，不等于排期；只有 5.2 的条目是当前架构计划。它们的共同点是
内容/知识/策略/输出，而不是 turn/commit/scheduler 机制，所以落在插件或 host，
不落在核心。字段级最小形状、行号证据与 2026-12-09 复核见 5.4.1；本表只做索引。

三个边界：

- **角色卡**：host 负责解析 PNG/JSON/CharX 与持久化；role contributor 只渲染字段；
  `first_mes` 用 `RecordStore.append("msg_append", ...)` 预置或专用 greeting contributor；`character_book`
  交给 lorebook；`creator_notes`/`extensions` 默认只进数据袋，不进上下文；不把 ST
  字段加进 `RoleCard`。
- **Lorebook**：条目、激活、递归、定时效果是插件语义；状态由历史/`game_view` 派生
  或由 host 持久化；声明了 `scan` 的注入可以参与扫描，但要有递归上限；不要把
  world info 字段写进 `conversation/types.py`。
- **Memory/RAG**：框架层不内置，也不再保留 memory 目录；外部示例插件在
  `examples/lorebook/`，提供 BM25、recall、VOLATILE contributor 与角色边界。
  render 只读，索引是派生缓存；事件时写入/混合检索仍按需；摘要/embedding 模型只在
  需要时走 5.2.4，不能让插件直接 import provider。
- **不迁移（host/product，不是通用对话架构）**：UI/主题/多用户/账号、聊天备份与
  导入导出、slash commands/quick replies、生图/TTS 管线、编辑器级角色卡 UI。
  需要时由 host 或独立插件提供。

#### 5.3.2 五条比具体功能更值得保留的原则

1. **两套投影**：per-role history 保存“我知道什么”，可选的 ConversationScope 保存
   “这场对话共同记录了什么”；不要用共享 transcript 取代角色知识边界。
2. **反应式与主动式分开**：World Info 是按内容/条件触发的 lore 检索；Director/beat
   是按进度/状态推进的主动揭示。两者都重要，但不要合成一个核心语义。
3. **派生数据不替代权威**：摘要、向量索引、关系/情绪快照都是可重建缓存；权威仍是
   `HistoryEntry`、`RoleCard` 与游戏状态。
4. **上下文是四层稳定性 + 尾部 trigger**：STATIC（系统/卡/世界观）→ SLOW（稳定摘要）→
   APPEND_ONLY（交互历史）→ VOLATILE（检索/场景/关系/情绪），最后追加 TRIGGER（本轮输入）；
   位置、预算、缓存和观测都围绕这个顺序。压缩只允许修改 APPEND_ONLY。
5. **责任分层**：host 拥有世界真值/卡/UI/导演状态；插件拥有知识/检索/策略/派生
   状态；核心只保留不变量、固定相位和通用接缝。

通过标准：

- 每个用例先以插件/bundle/host adapter 实现；
- 若必须改核心，记录“缺的是通用机制还是语义”：前者进 5.2，后者拒绝或归
  host / 主体会话包；
- 不把 ST 的字段/分类/动作枚举搬进 `conversation/types.py`。

### 5.4 其他 backlog（历史参考，非承诺）

参考 `Downloads/pi-main`、`AstrBot-master`、`SillyTavern-release`、`dsh-tavern-main`、
`astrbot_plugin_private_companion-main`、`项目/paper-reader-langchain` 与 `qq-bridge-main`，
只借用能落在现有接缝上的机制。

**已接入**：工具参数校验、工具输出字节/行数限额、工具回填后的继续决策、显式模型
路由与输出上限；context 中心已有默认关闭的 compaction 相位，以及按字符和完整轮次
压缩策略。

**尚未实现的 backlog**：

| 能力 | 参考来源 | 建议归属 | 状态 / 约束 |
|---|---|---|---|
| 事件时记忆写入、repository/retriever 分离、可重建索引、混合检索 | private_companion `memory/`；paper-reader `docs/retrieval.py` | 外部 role 插件；示例在 `examples/lorebook/` | BM25/repository/retriever 已落地；事件时写入、dense/RRF/rerank 与 World Info 导入未做 |
| registered/active/exposed 工具目录、串行/并行批执行、结构化结果 | pi `agent-loop.ts`、`ai/types.ts` | `role/agent/tools.py` | 未实现；tools 仍只读，结果消息保持源顺序 |
| provider 流式终态、stop reason/error、部分结果与 usage 留存 | pi `ai/types.ts`、`agent/types.ts` | `role/provider/` + `role/agent/` | say 增量投影与 provider/解析失败的部分结果已实现；stop reason 结构化仍未实现 |
| steering/follow-up 队列、整回合总超时与强制收敛 | pi `QueueMode`；paper-reader `agent.py` | `role/agent/` | 模型请求独立 `llm_timeout_seconds`，非模型处理独立 `processing_timeout_seconds`；steering/follow-up 队列与强制收敛仍未实现；不能绕过单票单回合与 generation |
| telemetry span、重试事件、cache/cost usage、幂等计量 | pi `telemetry/`；AstrBot `trace.py`；qq-bridge `token-ledger.js` | `observability/` + provider | 未实现；先做窄事件，不引入全局 OTel 常驻 |
| 多场景/大图管理 | 组合根/游戏侧需求 | `pipeline/` | 未实现；拓扑与角色生命周期边界 |

**已并入 5.2**：上下文投影/命名 section/稳定前缀、异步 contributor/provenance、
token 压缩/LLM 摘要、窄 PluginContext。不要再在 backlog 里重复。

**2026-12-09 扫描**：工具目录/stop reason/steering/telemetry 行的细化与新增项见
5.4.1；SillyTavern 字段级最小形状同样并入该节，5.3.1 目录保持为索引。

**已落地（外部示例）**：`examples/skills/` 用 contributor + read_skill 做按需技能正文与
allowed-tools 闸门；`examples/proposals/` 用只读工具 + after_parse 把提议并入最终
RolePatch。二者都不改核心合同，也不把 skills 渐进披露写回框架。

**不引入**：会话树/分支回放、durable task checkpoint、工具副作用与嵌套调用、完整
模型 catalog/OAuth、TUI/RPC、codemode、bash/edit/write、线性 session 状态管理、
skills 渐进披露、运行时动态加工具、onYield 自续跑、100ms 部分持久化、洋葱 stop
当回合取消、MVU 式全量变量写门。它们与中性历史、游戏权威和只读工具边界不符。

#### 5.4.1 2026-12-09 四库扫描：可执行借用清单（非承诺）

> 本轮重扫 `pi-main`、`AstrBot-master`、`SillyTavern-release` 与 `dsh-tavern-main`
>（v0.95.0 工作区），只保留能落在现有接缝、且证据明确的设计。`已登记` 表示
> 5.2/5.3/5.4 已有同类条目，这里补最小形状；`新增` 表示首次登记。行号以当前
> 工作区版本为准。
>
> 扫描结论：ST 最值得借的是注入模型（A1/B1）；pi 是回合/工具契约硬化（B2–B4）；
> AstrBot 是宿主边缘编排（A4/A7）；dsh 只借缓存纪律与回合后结算（B6/B7），
> 分支/回滚不借。

**A. 约束轨（零核心改动；插件 / 示例 / Studio / host）**

| # | 缺口 | 参考（file:line） | 最小形状与落点 | 状态 |
|---|---|---|---|---|
| A1 | lorebook 无世界书条目语义，无法导入 ST 内容 | ST `world-info.js:4080`（字段表）、`:4736`（预算）、`:4993`（sticky/概率）、`:5096`（递归）、`:299`（扫描来源）；dsh `sillytavern-compatibility.js:136`（单缝编译） | `examples/lorebook/` 增 WI 条目适配：key/keysecondary/selectiveLogic、constant、order、position/depth/role、probability、sticky/cooldown/delay、scan；每次扫描只掷一次概率，sticky 优先，内容累加到预算，ignoreBudget 后置；计时计数由 `msg_append` seq 派生；注入只进 VOLATILE 块。host importer 映射 V2 `character_book` | 已登记（5.3.1），补形状 |
| A2 | 检索只有 BM25，无向量增量索引/混合 | ST `extensions/vectors/index.js:463`（hash diff）、`:298`（递归切块）；AstrBot `knowledge_base/retrieval/rank_fusion.py:58`（每 KB 归一 + RRF 兜底） | 示例插件可选向量索引：内容 hash 分块表（可重建），追加补缺失、删除消失；有 embedding 能力才启用，否则 BM25；检索走 VOLATILE | 已登记（5.3.1/5.4），补形状 |
| A3 | 普通多角色无“谁回应”策略，仅 meeting 默认 floor | ST `group-chats.js:1242`（自然选择）、`:1197`（POOLED）、`:1002`（策略分发） | S1 激活策略插件：muted、talkativeness、点名优先、禁止自续、POOLED；只裁决 AUTO，FORCE 必须绕过；随机源可注入 | 已登记（5.3.1），落点改为 S1 插件 |
| A4 | 入站无洋葱前后阶段、限流、唤醒规则、按会话锁 | AstrBot `pipeline/stage.py:32`、`scheduler.py:53`（洋葱）；`rate_limit_check/stage.py:62`（STALL/DISCARD）；`waking_check/stage.py:110`；`utils/session_lock.py:33` | inbound 示例插件：限流、白名单、@/引用/前缀唤醒、每 UMO 串行。先扁平 middleware；确需前后对称时再补通用洋葱接缝 | 新增 |
| A5 | 正则/宏无正式落点 | ST `extensions/regex/engine.js:281`（作用域）、`:334`（depth/runOnEdit） | user_input→inbound middleware；ai_output→precommit（提交前改写）；prompt/world_info→contributor；拒绝对已存历史替换；quick replies 归 Studio | 已登记（5.3.1），补落点 |
| A6 | 摘要仅预算触发，无空闲/间隔触发与 stale 守护 | ST `extensions/memory/index.js:565`、`:399`、`:446` | `LLMSummaryCompactor` 增可选间隔/字数/空闲闸门，按 `(last_seq, role_id)` 丢弃过期摘要；摘要仍是 prompt 视图，不写记录 | 新增 |
| A7 | Studio 3 秒轮询 | AstrBot `core/log.py:241`（有界订阅）、`dashboard/api/logs.py:36`（SSE + Last-Event-ID） | Studio 事件/快照走 SSE，保留轮询兜底；不加鉴权、不暴露公网 | 新增 |
| A8 | 插件无命名空间 KV/配置 schema；无时间触发 | AstrBot `utils/plugin_kv_store.py:9`、`star/star_manager.py:611`、`cron/manager.py:37` | P3：KV 等第二个消费者（同 5.2.4）；cron 先用 host 定时器→GameSession 动词+幂等键，不绕过发票 | 新增（延后） |

**B. 非约束轨（需核心/框架演进，逐项批准）**

| # | 缺口 | 参考 | 最小形状 | 前提/触发 |
|---|---|---|---|---|
| B1 | ContextPolicy 无位置/depth/role、逐角色顺序、强制/可选预算 | ST `PromptManager.js:80`、`openai.js:1210`（骨架）/`:810`（depth 合并）/`:4199`（强制溢出） | 5.2.3 ContextPlan：命名注入项、VOLATILE 内相对/绝对插入、预留输出预算、mandatory 硬失败/optional 软跳过、逐项 token 统计 | 已有两个消费者（WI 位置、ST 导入），可启动 |
| B2 | 无结构化 stop reason；截断批可能执行工具；ToolResult 单载荷；工具批串行；无工具级用量 | pi `ai/types.ts:599`；`agent-loop.ts:296`/`:571`；`durable/harness/types.ts:140`；`usage.ts:6` | `LLMResponse.stop_reason`；length→整批工具不执行、只留已说台词；ToolResult 增 `details/diagnostics`；并行批按源序回填，任一 sequential 则整批串行；用量加工具维度 | 小核心，需批准 |
| B3 | 失败/中止 assistant 仍正常重放；压缩按字符而非 usage；溢出走重试 | pi `context.ts:10`/`:222`、`compaction.ts:279`/`:331`、`generation.ts:344` | 渲染时排除失败 assistant（不删历史）；以 provider usage 校正上下文用量；context-length 溢出转压缩 | 与 B2 同批 |
| B4 | 崩溃恢复无重启预算；失败后队列处置固定 | pi `scheduler.ts:378`、`generation.ts:404` | 同一 `origin_turn_id` 连续 N 次重开失败则 park 进 recovery report；pending 结算加 keep/withdraw 策略 | 小改恢复层 |
| B5 | 忙时输入只有 pending 合并，无边界放置/过期语义 | pi `agent-loop.ts:198`/`:333`、`inbox.ts:64`；AstrBot `follow_up.py:176` | 不新增队列：把边界放置、one-at-a-time、过期 unanswered、失败处置借进 pending 合批；先出与单票单回合的对照稿 | 设计稿先行 |
| B6 | 提示前缀无字节稳定约束，无缓存差异观测 | dsh `session-stable-prefix.js:169`、`worldbook-context-delta.js:49`、`request-cache-diff.js:1`；pi `context.ts:203` | STATIC/SLOW 按会话/回合冻结；变化世界书以 hash 增量块追加；Studio 缓存 diff 面板 | 与 B1 同批 |
| B7 | 回合后副作用无规范结算车道 | dsh `settlement-jobs.js:7`、`settlement-run.js:206`、`durable-task-mailbox.js:57` | 先用 `PluginAPI.spawn` 示例验证 before/settle/parallel/after；后台不得写历史或开回合；第二消费者再提炼核心接缝 | 插件先行 |
| B8 | Provider 不做错误补救 | AstrBot `provider/sources/openai_source.py:1078`/`:1223` | 请求副本补救：context-length 按整轮裁剪重试；模态不支持去图片；多 key 轮换归宿主 | 小改 provider |

**批次顺序（建议，非承诺）**

1. **B（契约硬化）**：B2+B3+B4+B8。验收：多工具截断回归、部分步渲染测试、
   崩溃循环 park 测试、溢出转压缩回归。
2. **A（ST 内容路径，零核心）**：A1+A2+A5+A6+A7。验收：导入 V2 卡+世界书、
   确定性预算、离线混合检索、作用域回归。
3. **C（接缝演进）**：B1+B6，B5 先设计稿。验收：depth 注入 + mandatory 溢出 +
   缓存 diff 面板。

顺序取 B→A→C；若 ST 导入需要 depth 保真，C 的 B1 子集可提前与 A 合并。

**2026-12-09 已执行（本轮）**

- **B2a**：`LLMResponse.stop_reason` 归一化（OpenAI complete/stream）；`length` /
  `max_tokens` 时整批工具不执行，逐调用发 `ToolRejected(reason="stop_length")`，
  只保留已说台词。
- **B4**：`recovery_restart_limit`（默认 3）；重开次数随票 meta 传递；超限时
  只修复不重开，写 `turn_recovered(restart_exhausted=True)` 并进入 recovery report。
- **B8**：`RetryingProvider` 对上下文超长做一次性请求副本裁剪重试
  （保留系统前缀与完整工具交换）；流式只在首块前补救。
- **A6**：`LLMSummaryCompactor` 支持 `summary_min_new_messages` /
  `summary_min_new_chars`；digest 前缀缓存已覆盖既有 stale 场景。
- **审计结论**：B3 不照搬——npc 的 partial 台词已经流式交付，保留在权威历史；
  B6 降级为 Studio/插件项（`ContextBlock.content_hash` 已存在）；B2b 诊断通道
  等有读者再做，B2c 并行批单独决策，B2d 工具级用量无消费者、跳过。
- **本轮未做**：B4 只做重开预算，pending 的 keep/withdraw 处置涉及取消/失败
  语义，另行决策；A6 只做消息/字数阈值，空闲触发归宿主；B8 只做上下文超长，
  npc 消息没有图像段，模态去图不适用。

**2026-12-09 补充不借**

- 运行时动态加工具（pi `durable/agent.ts:259`）：破坏白名单确定性。
- `onYield` 自续跑（pi `generation.ts:592`）：绕过票/回合身份。
- 100ms 部分持久化（pi `generation.ts:441`）：与逐 step 原子提交冲突。
- MVU 全量变量写门（dsh `mvu-write-gate.js:93`）：RoleWritePolicy + 字段级
  RolePatch 已覆盖。
- 洋葱 `stop_event` 当回合取消：只保留 inbound 语义。
- 分支/swipe/回滚、工具副作用、sandbox/RPC/TUI 维持 5.4 的不引入结论。

### 5.5 验证欠账

以下缺口来自已退役的 `AUDIT_2026-11-23.md`。`close_postcommit` 补偿、工具
gate/timeout、HookBus 异常隔离、Effect 外部输入、audience 私聊来源、causal 双输入
合并与 provider 关闭已在 v0.78–v0.85 回归中补齐；模型请求/系统处理分离超时、
`PluginLoader` 三层路由/逆序 teardown、纯动作与空输出直接断言也已补齐。
仍未覆盖的只剩：

- 真实模型小样本（需要外部 key 与网络，不进离线回归）。

### 5.6 不需要排期的方向

- 核心内置记忆/关系/心情/规划：外部 role 插件与 hooks 已足够；
- 核心内置因果/优先级/定向发言：graph/scheduler 的默认组件已经提供；
- 为兼容旧版本保留别名/垫片：与项目原则冲突。

## 6. 验收与维护

### 6.1 离线验收

```bash
python -m tests
python -m unittest discover -s tests -t .
python -m unittest discover -s tests/functional -t .
python -m unittest discover -s tests/scenarios -t .
python -m tests.scenarios.run_all
python -m tests.examples.demo
```

改动 import 关系必须额外确认 `tests/functional/test_architecture.py`。
真实模型冒烟只使用环境变量 `NPC_LLM_BASE_URL` / `NPC_LLM_API_KEY` /
`NPC_LLM_MODEL`，不进入默认离线套件。

### 6.2 设计变更检查

1. 先判断是否真的需要改核心：能否用现有接缝表达？
2. 只能加规则时走 plugins；需要完整会话流程时走 `conversation/meeting/` 或按框架
   演进新增主体会话包；不得两边都改。
3. 新增共享字段前，先尝试侧表、`meta`、`payload` 或 `configs`。
4. 任何新语义都要有对应场景或功能测试；跨层 import 改动跑架构护栏。
5. 同步更新 `AGENTS.md`；设计理由、删除项和路线变化更新到本文件。
6. 不保留向后兼容层；直接改到最新设计并同步测试与文档。
7. 新功能先按 1.3 判定归属：host / 插件 / role hook / 主体会话包；只有通用机制
   缺失时才动核心，不能把某个产品的内容语义写回框架。

## 附录 A：版本演进

| 版本 | 主要变化 |
|---|---|
| 0.43–0.45 | 回合级激活、Effect 目标侧投递、flow/depth/epoch 时序与预算；后续被 0.50 取代 |
| 0.50 | runtime 简化重构：六 invariant、effect 唯一通道、单槽位顶替、单 FIFO+N 槽、先记录后排队；传播/因果/优先级/记忆/定向发言改为插件 |
| 0.51 | role 域提到 `conversation/role/`；runtime 散文件合并；协议归位 |
| 0.52 | 类型归属整理：shared 只留跨膜合同；工具载荷、效果机制、意图常量归位 |
| 0.53 | 摊平 runtime 文件，合同与 plugins 类型合并为 `conversation/types.py` |
| 0.54 | 删除 `shared/`，合同模块集中到 conversation 根；确立“合同是层内叶子”护栏 |
| 0.55 | `conversation/types.py` 成为唯一类型枢纽；解析器下放；输出/状态类型归位 |
| 0.56 | 执行机制回拢到 `conversation/runtime/` 包；根目录只留 5 个合同 |
| 0.57–0.58 | 拆平 `npc_agent` 包层；测试区统一收进 `tests/`（functional / scenarios / examples / support / content） |
| 0.59 | `plugins/reference`、`role/hooks/reference` 改名为 `defaults` |
| 0.60 | 核心 effect kind 收缩为 perceive/cancel/activate；initiate 合并为 activate+intent；card 更新移出核心；门面与死接口清理 |
| 0.61 | runtime 抽出可继承工厂/决策钩子；新增 `conversation/extension/` 与 `Pipeline(runtime_cls=...)`；meeting 试点 |
| 0.62 | 卡更新直接调用 Role；GroupRouter 移入 inbound；plugins 只留默认件，extension 只留替换流程 |
| 0.63 | runtime 门面按职责重排；`TurnRunner.execute` 稳定入口；拓扑私有、influence 只读视图化；`wait_idle` 与后台任务修正 |
| 0.64 | update_edge 只改拓扑；权限取消移入 influence；TurnState 与 TurnRunner 同址；TurnOutput 移入 output；删除 translate |
| 0.65 | turn 命名整理：role_agent.py、runtime/turn.py、turn_state、AgentTurnOutcome、AgentTurnHost |
| 0.66 | plugins 命名整理：policy_chains.py、default_actions.py、install_actions；extension 按完整流程组织 |
| 0.67 | ports 改为 input_port/output_port；场景改名 causal_propagation；api.py 保留按层同名约定；补齐 docstring 与排序；文档最终重排 |
| 0.68 | 补回功能审计缺口：入站 gate、工作 meta、观察持久化、传播来源、aging、模型效果权限/配额与准确统计；拆分正交权限插件，引入 ChannelPlan 与 install_preset |
| 0.69 | 补全插件接缝：决策/角色钩子上下文、历史与角色游戏视图、ORDER/READY 组合、Action/Effect/Tool codec、异步 Effect、输入 middleware、PreparedTurn 提交前策略；会议按 meeting_id 隔离 |
| 0.70 | 合同去过度设计：稳定控制字段与开放 payload 分离，HistoryEntry 与 LLM Message 分离，Effect 瘦身，RoleCard 开放 data，ContextPolicy 通用化，游戏输入端口拆为可选能力 |
| 0.71 | 外层接入：GameAdapter/AdapterLifecycle/AudienceResolver/ActionResult 契约，GameSession 与 build_game_session 装配入口，demo 迁移；role 按中心文件 + 功能文件重组，新增默认关闭的 compaction 相位，memory 独立成包，hooks/defaults 退役；历史 AUDIT 的有效边界与测试欠账迁入本文件后删除 |
| 0.72 | 准入与执行拆分：RoleRuntime 成为准入账本（pending / AdmissionTicket / active Turn），Turn 成为叫号后的执行状态唯一所有者并在 settle 后才放行下一张票；HistoryEntry 加 seq 与 knowledge_upto，pending 按水位合并；effect 禁止自目标，Turn 内只 send 不等待；TurnRunner 退役，忙时策略改名为 BusyPolicyChain |
| 0.73 | 单角色正确性 + 激活三态：修复换票竞态（先存 required pending 再撤票，wait_idle 计入 pending）；Turn 加 committed 标志，提交后中断只发 CompensationNeeded 不发 TurnAborted，close_role 按事实判补偿；保存失败回退 seq；defer 回执等待结算。Activation NEVER/AUTO/FORCE 落地：外部 Effect/EngineEvent 默认 NEVER（零 token），perceive_role 默认 AUTO，direct_event 默认 FORCE；GateChain 返回三态（deny-wins，兼容 bool），FORCE 跳过闸门与 S10 直接 required 顶替；intake 紧急→FORCE |
| 0.74 | 输出处置四桶：新增 TurnOutputPlan / OutputRouter / RoleUpdate 合同与默认 DefaultOutputRouter；RoleHookAPI.register_output_router 可替换；PluginAPI.register_role_update + RoleUpdateRegistry 扩展角色写回；PreparedTurn 改持 plan，S11 改写整个计划；Role.commit_plan 原子应用 role_updates+history 并回滚卡/策略/历史/seq；纯文本默认作为 say，结构化输出按 say/actions/effects 分桶 |
| 0.75 | 两层结果边界收拢：ResponseParser 统一模型 schema/parse；ModelResponse 与最终 GameResponse 拆分；ResultRouter 产出 TurnProduct(RolePatch + RuntimeCommands)；Runtime 提交前解析 actions/effects；Role.apply 原子应用全部本地修改并返回实际 seq；RoleUpdateRegistry 收进 role.py；HistoryCommitted 改持独立 patch 快照/trigger；删除 output_plan/OutputRouter/commit_plan；修复 ResponseParsed 提交围栏、关闭补偿/归档一致性、required pending 回执取消、自定义观察水位、插件后台任务关闭与 RoleHooks 异步适配；新增格式、路由、竞态、解码失败、异步钩子与回滚验收；functional 测试按 architecture/contracts/runtime/role/agent/plugins/pipeline 收敛为 7 个归属文件 |
| 0.76 | 双运行时与会议协议包：ConversationRuntime 改名 SingleRuntime；meeting 拆为 types/scope/router/policy/meeting_runtime；MeetingRuntime 增加角色预约、session 私有完全图与剪边、结构化 Act、audience/visibility、eligibility/floor/termination、取消/超时/上限、不可变快照与会议事件；新增 install_meeting_scheduling 组合因果 READY 与优先级 aging，propagation 跳过会议提交；新增 CausalGuard 在 Effect 路由阶段拒绝因果环；补齐 wait_idle、调用方取消、close_role 与 runtime close 的会议收敛回归；修复终态竞态、middleware 后会话边界复验、匿名 Act 元数据泄漏与等待者取消串扰；边修改收敛为 runtime 专属接口；新增 runtime 专属 join_meeting/leave_meeting 成员生命周期；MeetingAct 支持 action-only，默认 floor 优先点名候选，活动快照增加当前话轮与 MeetingTurnStarted；新增会议 functional 回归与故事场景 |
| 0.77 | 对话层收尾审计：ResponseParsed/TurnCompleted 深拷贝事件载荷，TurnCompleted 在输出与 total_ms 后发布；原生工具调用支持文本+tool calls；HookBus 注册快照；CausalGuard 区分提交/中止，中止依赖不错误放行；meeting audience/visibility 约束当前话轮角色 Effect，join 校验 max_members，终态拒绝成员/边修改，快照/Act 深拷贝；新增单角色与会议审计回归；类型/默认件归属整理：trigger_text 下沉为各使用方私有实现，EventStream/效果机制移出 types.py，SlotState 上移，intake+decision 合并为 runtime/activation，预设/配置统一为 activation，effect 相关合并为 effects.py，plugins/defaults 按 runtime/graph/scheduler/actions/effects 归位 |
| 0.78 | 多角色能力分文件收束：graph 分为 edges/topology、routing（权限/受众/可见性）、propagation（传递）、subgraph（私有子图）；scheduler 分为 causal/priority/serial，MeetingRuntime 直接组合因果 READY 与 aging ORDER；meeting 内部拆为 sessions（预约索引）、boundaries（Effect 边界）、acts（投影）与 meeting_runtime（编排）；plugins 只保留 api/host/policy_chains，tool_registry 移到根层、角色/运行时只读投影并入 runtime/views；新增 GraphScope、基础规则叠加、定向标记清理与原生会议调度回归 |
| 0.78.1 | 全仓库规范与边界审计：修复发票后入队前取消漏票与换票结算窗口；内部 effect 使用空 source + runtime_internal 元数据避免角色 id 碰撞；边界闸门严格 bool fail-closed；插件模块先注册 sys.modules；GameSession 事件只读投影；会议 middleware 后重绑可信会话令牌、取消清理屏蔽中断、Act 动作深拷贝；协议与类型标注收尾；docstring 按理解成本保留单行或多行设计说明，完善模块职责边界注释 |
| 0.78.2 | 外层与测试收尾：OutputDispatchError 保留部分执行前缀，GameSession 补感知封装与只读事件，Pipeline 关闭失败仍清理 provider，预设覆盖拒绝未知键；tests 新增竞态、边界、加载器、会议与压缩回归并清理死代码/旧存档；Studio 补齐网页工作台、深拷贝事件快照、停止与服务器清理修复，CLI/API/浏览器验收通过 |
| 0.78.3 | 激活收束为唯一三态控制面：删除 initiate 独立闸门与 `register_initiate_policy`，所有触发共用 ActivationContext/S1 策略链；删除 `initiate_role` 门面、核心 `activate` kind 与全部 intent/intent_kind 字段；输入原因文本进入开放 payload，呈现方式由外部显式声明 message_role；`Effect.activation` 非空且默认 NEVER，EffectResult.activate 改名 request_work；闸门只接受 Activation，模型可声明效果只允许 never/auto |
| 0.79 | Role 扩展面收敛：protocols 公开面与内部端口分离，RoleServices/Role 不再从 role 包入口导出；RoleStore 核心合同缩到 load/save；MemoryStrategy 删除并改为通用 ContextContributor；ResponseParser/ResultRouter 从 RoleHookAPI 移到 Pipeline/build_game_session 装配；删除 before_parse，after_context_build 移到压缩后，before_llm_request 改为不暴露 messages 的 LLMRequestOptions；Role.card 与 contributor 输入改为独立副本；新增 RoleUpdateTarget 与 Role.apply 重入保护；压缩 DTO 改为按需导入；收尾修复 agent 事件/请求隔离、工具单批上限与失败后置 hook、重复 call_id、压缩报告与开放数据校验、provider 重试请求隔离、JSON/MemoryStore 严格存档边界 |
| 0.80 | 引入最小 RecordStore：Record 只有 seq/kind/data，Store 只提供 append/append_many/read；Role card/state/history 改为记录投影，打开时重放、关闭不 flush；Runtime/Agent 在 input/turn/model/tool/effect/output/error 权威点落记录；新增 GameView 与 role_updates、RoleUpdate declarable 元数据；SpeechPropagation 改为交付后传播，TurnResult.spoke 表示实际执行的 Say；Studio 与 MemoryStore 改用记录水位重建，移除独立 RoleStore/JsonRoleStore 与 JsonlEventLog |
| 0.80.1 | 审查修正：Role 使用 role_opened/role_snapshot 确定性重建，更新 handler 不在重放时重复执行；执行审计记录改为 best-effort，提交/交付后记录失败不改变结果；JSON 记录拒绝非有限数并统一 tuple 投影；HookBus 观察者载荷隔离；GameView 严格校验；模型 schema/parse 一致；会议按实际 Say/action 投影部分输出；TurnSettled 统一清理传播与效果配额；Studio 从记录重建提交/输出/知识，修复字典合并、混合视图与组合存档版本/目录清理；demo 工具与组插件配置迁移 |
| 0.81 | 上下文收敛为 STATIC/SLOW/APPEND_ONLY/VOLATILE 四层 StabilityTier + 尾部 trigger，并支持同层显式 order；记忆检索移到历史之后；压缩合同只接收/返回 APPEND_ONLY 历史，非历史层超预算直接失败；HistoryEntry.seq 改为 msg_append 的全局记录序号并删除 record_id，history 可临时替换/删除并从 Store 重建；Role 删除 state，只保留 card/history/高水位；AdmissionTicket.observation_seq 让当前触发观察只在尾部呈现一次 |
| 0.82 | Role 单角色主对象与唯一门面：新增 CardChange/HistoryChange/StrategyChange 三类声明式修改命令，Role.apply_change 直接应用，RoleManager 只保留 apply_change/commit 与读取/生命周期；History 持久修改追加 msg_modify/msg_delete 事实并从 Store 重建，临时修改使用本地负序号且重载丢失；RoleServices 继续只做能力组合，不持有 card/history 状态 |
| 0.83 | Role 状态与封闭命令：RoleCard 只保留内容，context/tool/plugin 配置进入开放 configs；RoleUpdate 固定 card/history/configs 三种字段，RoleUpdateCodec 严格解析 payload；RolePatch 成为 RoleUpdate 的原子事务，Role.apply_patch 统一生成审计/快照/历史记录并一次写入 Store；RoleUpdateRegistry 与顶层自定义 kind 退役；ContextPolicy 增加层内 source_order，未声明 order 的来源默认排在本层最后；能力接口统一在 role/protocols.py 暴露为 ContextProtocol/ProviderProtocol/StoreProtocol，context/provider/store 文件夹只保留实现，压缩 DTO/错误/校验留在 context/compaction/types.py；protocols.py 公开面只保留六个 hook 与 ContextProtocol/ProviderProtocol/StoreProtocol，ContextProtocol.add_block 只做一次性临时块，长期上下文来源归 Context 内部 |
| 0.84 | 外层完善与全树收尾：build_game_session 把预设名/组件覆盖/权限前置校验提到创建 Pipeline 前并透传 tool_gateway；Pipeline 内部件（分发器/边界/注册表/builder）私有化，只留 events/records/runtime/roles 装配访问点，GameSession 补 register_context_source 与 enable_channel_permissions 转发；ChannelPlan 收为纯数据，卡片 influence→权限提取下沉 tests/support/assets；inbound 组展开统一为 GroupRouter（新增 resolver()），group_resolver 成为静态包装；dispatcher 事件 data 深拷贝、loader 工厂类型对称与排序 docstring 修正；WorldStatePort 保留（get_world_state 实际在用）。role/conversation 收尾并入本版：role_store.py 承担角色记录编码/重放/原子提交，context 拆 sources/render/trigger、compaction 拆 compact/strategy/validation（删除旧 types.py 与 base.py），外部输入收敛为唯一 Effect（删除 PerceivedEvent/StateUpdate/StateUpdatePort） |
| 0.85 | Studio 结构重构与正确性收口：engine 拆为 assembly（会话装配）/ records（studio_* 记录与事件窗口）/ ledger（事实台账）+ 瘦身门面；所有写操作共用 mutation 锁，策略切换等待在途提交；事实揭示写 studio_reveal 记录单点重放，实时与重启知识一致；输出只从 action_result 记录重建；角色编辑热更新不重建会话；快照输出/提交/事件窗口有界并上报总数；项目编辑保持显式保存并暴露 project_dirty；服务边界校验 message_role/source_id；studio 测试 21→31 |
| 0.86 | Turn 耐久与实时上下文：终态事实收口、`abort_turn`、启动对账（快照快进+修复+可选重开，postcommit 只补偿）；pending/ticket 持久化与撤票记录；激活两变量（三态 + defer/queued/interrupt 强度）；唯一 pending 批次合并与 settle 重判；每个 step 请求重建活上下文（历史/卡/GameView + transcript），step 逐条提交；卡更新实时生效；`GameView.revision` 提交前校验；JSONL 追加写/尾部修复/检查点投影；`Effect.idempotency_key`、effect/action intent→outcome 记录、有界去重账本与动作 outbox 报告；真实 kill 崩溃测试；WS2 核心（token 预算、自动截断/摘要钩子、工具结果落盘、usage 账本）；会议悬空 Turn 不误重开；JSONL 偏移索引（含 kind）与 `read(after_seq)`/`read(kind)` 快速读；`ActionRecoveryCoordinator` 宿主动作恢复；真实 kill 覆盖提交后 effect 发送前、效果发送中、恢复事件处理中；运行时启动缓存（账本/幂等/用量/动作 + 水位指纹）与 `RoleStore` 检查点快进；会议级对账（`meeting_recovered`，只补偿一次）；快照暴露 recovery/usage；Turn 内 step 化（每步 say/actions/effects 先提交交付再执行工具，逐 step 流式；stale/precommit 只保留已说台词；恢复报告 steps_committed；每步 usage 独立落账；会议 act 按 step 投影、纯工具步不留沉默；Studio 步骤面板）；整回合 `turn_timeout_seconds` 超时收敛；重开意图持久化（崩溃后继续发票）；functional 223→269，离线 297 |
| 0.86.1 | Provider 能力/回退与 Lorebook：`ProviderCapabilities` 声明模型/模态/上下文窗口；无 `tool_use` 时工具消息降为 user 占位并移除 schema；超窗口只裁最旧非系统消息；`FallbackProvider` 显式模型优先、失败切换、流式首块后不切换；`is_fallback_eligible` 区分认证/限流/服务/上下文问题与非法请求；Studio provider 配置支持 modalities/context_window。外部 Lorebook：BM25、按 role 分片/指纹增量、recall 只读工具、VOLATILE contributor、audience/secret 边界与关闭清理。P18：TrustLevel/ContextBlock.trust、非 SYSTEM 数据边界、Redactor Studio 事件/快照脱敏、解析失败日志去原文；离线 320、Studio 35 |
| 0.86.1 能力面补充 | P10 tool 对保护：窗口裁剪按完整 tool_call/tool_result 单元处理。P12 Skills：`examples/skills/` 元数据常驻、read_skill 正文按需、allowed-tools 闸门、模板展开与 Studio 可选装配；核心零改动。P13 proposal tools：`examples/proposals/` 只读工具写回合缓冲，after_parse 仅把提议并入最终 RolePatch，提交仍走 PrecommitChain/Role.apply_patch；子代理未做。审计修复：JSONL 索引失败不再隐藏已落盘记录，提交后未交付 step 发补偿事实，并发幂等投递、pending 对账、Studio 保存/快照锁/脱敏/技能授权/模板二次展开。离线 356、Studio 46、场景 12/12 |
| 0.87.0 | History 视角渲染重构：新增 `HistoryObservation(event_kind/modality/relation/identified/source/trust)` 作为投递侧中性感知事件；`HistoryEntry` 改为写入时已渲染的角色视角条目，保存 `lane/text/trust/relation/...` 与最小 provenance，移除 `message_role` 的内容分类职责；新增 `conversation/role/history.py` 渲染注册表、默认 message/speech/action/world_event/silence/tool/summary 渲染器与必达 fallback；`Pipeline.register_history_renderer`/`GameSession` 暴露新感官扩展点；graph/meeting/perceive 投递统一带 event 标签，Graph 按 direct/observer 区分“对你说/你听到”，会议 speech 走 user 侧、action 走 system 事实、匿名不泄漏 source；own speech 直接生成 assistant 条目并在 Turn.commit_step 补 step/event_id；Context 只按 entry.lane 组装并逐条应用 trust；RoleStore 写入新字段并兼容旧记录（丢弃 message_role 后推导 lane）；新增渲染/感官/fallback 回归测试。离线 360、Studio 46、场景 12/12 |
| 0.88.0 | Store 记录配对规范：Store 本体保持 seq/kind/data 不变，新增 `conversation/role/store/record_contract.py` 作为全部 kind 的唯一契约清单（域归属 + STATE/AUDIT/DERIVED 分类 + 写入口/读取方），`RecordContractTest` 用 AST 扫描守护“写出的每个 kind 已登记、恢复投影不消费 AUDIT、state 写读往返”。移除遗留 `card_version`（RoleView/Role/RoleRuntime 计数、`role_card_version` 记录、账本与快照字段、投影死读），上下文版本收敛为 `(last_seq, game_view_revision)`。修复幂等恢复：`_load_delivery_ledger` 折叠 `input_received`，崩溃在 intent 前的输入重启后同键仍拒绝；`effect_intent` 补完整 effect 载荷、`IncompleteEffect.effect` 可重建供宿主重放；会议 `priority` 进快照与 rebuild。pending 只存末触发、定向受众瞬时、图拓扑游戏权威等列为有意边界。离线 367、Studio 46、场景 12/12 |
| 0.89.0 | conversation 全量审查修复（6 分区深读 + 合同层审查，逐条核实）：causal 依赖改为回合正常完成（TurnCompleted）才满足，部分提交不放行、中止撤销完成标记；工具声明/白名单实时读活配置（数值预算循环级稳定），`AgentTurnHost` 补 `commit_step` 默认实现、删死 `streamed_say`；`Graph.out_edges` 读时解析权限（精确→通配），通配变化不再留过期边策略，`set/remove_permission` 与改边对称触发撤票对账；插件屏障超时改 `asyncio.wait` 不再误杀 blocking 任务，路由中间件非法返回隔离为 `route_middleware_invalid`；settle 二次裁决复查 busy 并重新合并 pending，消除双票竞态；启动对账加锁防重复上报，必跑 pending 不再被悬空回合抑制、重开票后经 `restore_pending` 重新登记，终态快照携带未结算 pending；JsonRecordStore 写失败尽力回卷前缀、损坏报错不再静默供旧缓存、检查点重放从 `record_seq` 快进；历史渲染补 `("*","*")` 全通配查找与 self 动作视角，双重失败兜底保持匿名；RoleCard 裸字符串按单元素收敛；压缩字符路径保底最新轮 + 失败回退，摘要缓存按内容重叠复用（滑动窗口稳态不再每回合全量重摘）；provider SDK 重试收口到 RetryingProvider（`max_retries=0`），429 quota/billing 先判不可重试，流式预算只计模型块等待，Routing/Fallback 透传能力声明；会议终态快照深拷贝、剪边对匿名投影同样生效、中途中止回合仍投影已提交 Act、`wait_idle` 排除当前 owner 防活锁、中性 source 改空来源；移除 `PendingActivation.future` 兼容字段、`Graph.transmit`、`text_tool_envelope`、`project_action_outbox`、`current_turn_id` 等死代码与冗余深拷贝、EffectGuard 三重订阅；Redactor 缓存秘密排序、`to_jsonable` 集合顺序确定、原子写 fsync 父目录。Turn 内提交两段落盘的掉电窗口本轮有意不动，待专项重构。离线 385、Studio 46、场景 12/12 |

| 0.90.0 | Turn 内流程收口（逐 step 提交已是现状，本轮清理旧设计残留并补齐"执行即记录"）：删除 `_finish_turn` 不可达的整回合兜底提交与 `AgentTurnOutcome.product/blocks`（`model_response` 保留为观测出口），`_generate` 返回标注修正为 `AgentTurnOutcome`，`turn_started.context.last_seq` 改读真实视图水位。工具结果落历史：`AgentTurnHost.record_tool_exchange` 缓冲工具交换，Turn 在下一步提交前与收尾/中断时按 step 交错写入 `tool_result` 历史条目，跨回合不再失忆、中断随不完整回合保留（只读工具崩溃后由重开重新执行）。自身动作/效果落历史：本步实际执行的非 Say 动作与受理的效果写 `relation=self` 的 `action` 自身观察。掉电窗口关闭：启动对账 `detect_committed_steps` 读带 turn_id/step 戳的 `msg_append`，把"历史已落盘但缺 `role_patch_committed` 标记"的悬空回合升级为已提交，只修复/补偿不重开（纯卡更新无历史戳不在范围）。新增幻影提交/工具中断保留/自身观察回归。离线 389、Studio 46、场景 12/12 |

| 0.91.0 | 激活/工作需求模型收敛：删除 `ActivationStrength` 与 `defer/queued/interrupt` 两变量组合；`Effect.activation` 只回答 never/auto/force，`FORCE` 可带 `preempt` 在提交点前中止当前 Turn，提交点后只报 `CancelTooLate`；`ActivationDecision` 只返回 activate/reason，策略不能替发送方承诺必做；忙时 AUTO 进入软 pending、FORCE 进入硬 pending，硬意图即使被刷新步看到也必须再跑。准入活性：取消纪元区分 cancel(all)/close（丢弃批次）与 abort/cancel(turn)（保留但不立即出票）；`wait_idle` 等待活跃 Turn、可派发票与在途 settle，持留票与孤儿 pending 不阻塞；启动恢复的孤儿 pending 只登记不自动出票。记录改为 required/preempt，recovery cache v6，旧 strength 记录流不迁移。离线 410、Studio 47、场景 12/12 |

| 0.92.0 | 角色写入边界与超时分离：新增 `RoleWriter`/`RoleWritePolicy`，模型、插件、宿主、运行时内部各按字段路径白名单写入；模型 `role_updates` 在解析后、`after_parse` 前过滤（默认只允许 `card.data`，可通过装配策略增加 `card.goals` 等），插件 `update_card` 默认允许卡内容与 configs，宿主默认不限制，内部只写历史；`Role.apply_patch` 在提交点整体拒绝越界补丁。超时拆分：`llm_timeout_seconds` 仍只约束单次模型请求并走 provider 降级；新增 `processing_timeout_seconds` 只累计 Turn 非模型阶段，模型等待暂停计时，超时以 `processing_timeout` 中止并保留已提交 step 补偿；终态落地后不再转中止。节点入口锁拆分：effect/观察串行段与激活裁决/事件广播分离，内部 cancel 走控制旁路，取消纪元在账本段复查。上下文 contributor 共享同一份只读 trigger 快照；Studio 快照按记录水位与项目对象复用事件/步骤/脱敏投影；路由上下文使用刷新后的 trigger，卡片更新字段常量收敛。Python 下限升至 3.11。工具 transcript 只保留尚未落历史的尾段，step 提交成功后丢弃已写入历史的工具交换；终态 `turn_completed`/`turn_aborted` 的落盘投影剥离 `blocks`，事件与返回值保留完整上下文；会议每个 scope 只创建一个终态 task，并发 finish 共享清理并只发布一次 `meeting_finished`。另清理 supersede 序列、step 流收尾、未使用 `_defer` 与 graph 权限同步路径，复核示例和 Studio 写路径。测试资产收敛共享 provider/host/trigger 与角色检查点夹具，crash 后提交窗口改 mode 表，Studio 标准用例共享 asyncSetUp，并补 GameSession 超时/恢复策略转发与 start 幂等回归。存储升级：新增 SQLite WAL `SqliteRecordStore`（单事务原子批次，Studio 存档默认）与 JSONL 提交标记日志（掉电不留批次前缀）；`RoleStore` 检查点改为增量日志（基帧 + 追加帧 + 链式摘要 + 几何压缩），10k 基准 append p50 从约 3.0ms 降至 SQLite 约 0.07ms，检查点累计从约 4.4s 降至约 0.25s；`StoreProtocol` 保持同步提交语义。收尾：meeting 从 `conversation/extension/meeting/` 提升为与 runtime 齐平的 `conversation/meeting/`，删除 extension 目录；新增 `runtime_kwargs` 让 Pipeline 透传会议策略/限制；修复会议重启 id 复用、收尾竞态丢 Act、图撤权误取消、匿名标识泄漏与插件关闭后派生任务。外层接入收尾：`EngineEvent` 透传可选 `idempotency_key` 并深拷贝广播载荷；输出端口非法回执归一为 `ActionDispatchError` 且保留已落账动作事实；入站中间件非法替换值按丢弃处理；loader 禁用态保留 configure 配置、未知禁用名不再伪成功，预设安装失败关闭 API；`GameSession.stop` 只执行一次且停止后拒绝重启；架构护栏把相对导入还原为绝对模块名；Studio 重启以项目为权威校正记录重放的角色卡、HTTP 超时只放弃等待不中止写操作、reset 清理检查点与恢复缓存、脱敏忽略过短秘密值；lorebook 记忆水位可随角色记录流恢复重置、事件重放保留首次时间地点；proposal 默认写入策略收窄到 `card.data` 与 `configs`。离线 442、Studio 52、场景 12/12 |

| 0.93.0 | 跨层协作收口（conversation / inbound / 外层接入）：广播 `EngineEvent` 的幂等键按收件人展开并保留事件级 trace，修复 runtime 全局幂等账本只放行第一个收件人的问题；speech 传播按 step 还原流式前缀+后缀为同一句台词，避免换行拆开；工具交换历史提交失败不再清空缓冲，回合收尾可重试；`drain` 覆盖“票已派发、Turn 未建立”的窗口并受 `drain_timeout` 约束；会议级启动对账加独立锁，并发首次 `open_role` 不重复写 `meeting_recovered` 或重复补偿；删除 `GroupRouter.broadcast` 死代码；Studio 提交后复用同一份记录快照做事件窗口与脱敏，并按存储 `latest_seq` 取水位，避免每次提交重复全量读取。新增广播幂等、流式传播、工具缓冲重试、会议并发对账回归。离线 446、Studio 52、场景 12/12 |

| 0.94.0 | 开发者高层对话接口：GameSession 新增 receive/tell/notify/ask/speak/say/announce/connect/disconnect 与 InteractionResult（delivered/reason/turn/changes、replied/say），隐藏 Effect/Activation/边权限与传播细节；剧本 say 直投目标且不写来源历史，生成式与剧本式共享受众、匿名、幂等与传播控制。传播控制：turn meta 支持 max_depth（0=只输出不传播，per-turn 不超过全局上限，深度预算随 speech effect 传递）与 speech_activation（NEVER/AUTO/FORCE，只作用于当前层听众）；合批时受众取交集、匿名优先，max_depth 取最小、speech_activation 按 NEVER>FORCE>AUTO，恢复票据保留合并 meta。定向受众支持实名/匿名（_DirectedAudience.visible），叫号后、Turn 前从 meta 绑定；边配置随 routing 安装常驻同步进权限表，后启用权限不丢边。角色变化：InteractionResult.changes 汇总已提交字段与越界拒绝（path-level，如 card.goals/configs.private），新增 RoleUpdateRejected 事件；可见 speech/识别输入的 trigger 补 source_id，匿名/悄悄话不补。新增三幕 story_demo 与 announce/传播控制/changes/来源/合批回归；离线 452、Studio 52、场景 12/12 |

| 0.95.0 | Studio 开发者动词工作台与故事案例：`ScriptStep` 从 EngineEvent 输入升级为 receive/announce/tell/notify/ask/speak/say 高层动词，加载期校验目标/说话者/听众/回应受众/匿名/抢占/传播参数；StudioRuntime 统一经 GameSession 高层接口执行脚本、场景与手动输入，`InteractionResult.changes` 写入 `studio_change` 记录并在工作台“角色变化”面板重放。网页工作台新增动词选择、目标/说话者/多听众、回应受众、激活/抢占/匿名/最大深度/听众反应、单步脚本执行与剧本步骤增删改移；事实/通道/场景可在工作台编辑并实时生效，事实台账按项目初始知识 + 已记录揭示重建；角色可在引用为空时创建/删除；整份状态导出/导入通过存储 `replace_records` 保留记录序号、历史、输出与知识；工作台每 3 秒自动刷新；新增 greyhaven / whisper / council 三个可运行故事案例。pipeline 补齐 `announce` 的 audience/whisper/interrupt 参数，与其余广播收件人控制对称；`announce` 的可迭代 audience 只归一化一次，避免多收件人共享生成器；场景输入恢复 `world_event` 历史语义，并支持来源、激活、呈现、传播深度与听众反应等控制，内置场景默认 `max_depth=0`；工作台新增场景编辑与脚本“新建步骤”模式。同版收口 stop_reason 截断保护、恢复重开预算/park、上下文超长请求副本补救与摘要触发阈值（2026-12-09）。Studio 74、离线 462、场景 12/12 |

> 通用 ConversationScope、插件自定义入站与 rule_based/host_scripted 预设仍是未排期
> 方向（见 5.2.2）；会议与私有单角色任务真正并行需要单角色核心演进，另行批准。

> 0.81.0 发布时基线：213 tests / 11 scenarios / Studio 21 / demo + 4 示例插件冒烟通过
> （旧 v6 角色存档按无兼容策略拒绝；demo 冒烟使用干净存档目录）。
> 2026-12-03 收尾后基线：233 tests / 11 scenarios / Studio 31（全量回归通过）。
> 本文档只保留决策依据和路线；具体合同、入口和操作步骤以 `AGENTS.md` 与代码为准。
