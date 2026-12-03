# npc-agent 项目指南（v0.85.0）

> 版本：**0.85.0** ｜ 基线日期：2026-12-03
> 离线测试：**233 个（全量回归通过）** ｜ 场景：**11 个（11/11 通过）** ｜ Studio：**31 个（通过）**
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
3. **单票单回合**：一个节点最多一张在途取餐票 + 一个活跃 Turn；忙时新激活只能
   换票或成为唯一 pending；Turn settle 后才放行下一张票。
4. **并行默认**：一条外部输入激活多个节点时，各自独立、并行执行，上限 = 执行槽数 N。
5. **FIFO 调度**：全局一条等待队列 + N 个匿名槽；默认先到先得。
6. **effect 唯一节点操作通道**：外部输入、节点交流与工作请求都以 Effect 表达；
   节点只有一个入口 `receive_effect`，注册表分发。角色自更新走 `RoleManager` 门面；
   角色不能把 effect 指向自己，`source_id == target_id` 直接拒绝。

**关键入口**：

| 入口 | 位置 |
|---|---|
| 游戏接入门面 | `pipeline/session.py`（GameSession） |
| 游戏会话装配 | `pipeline/assembly.py`（build_game_session） |
| 游戏适配契约 | `pipeline/adapter.py`（GameAdapter / AdapterLifecycle / GameStatePort） |
| 系统组合根 | `pipeline/core.py` |
| 默认栈预设 | `pipeline/presets.py`（minimal / standard / causal / full） |
| 显式通道计划 | `pipeline/channels.py`（ChannelPlan：纯边/权限数据；建图走 runtime.update_edge） |
| 单角色对话门面 | `conversation/runtime/runtime.py`（SingleRuntime） |
| 全局图门面 | `conversation/graph/graph.py`（Graph：拓扑 + 方向策略 + 逐边投递 + 路由/传播） |
| 图内部实现 | `conversation/graph/`（edges / topology / routing / propagation） |
| 会议私有子图 | `conversation/graph/subgraph.py`（GraphScope：会议全连接图） |
| 多角色调度 | `conversation/scheduler/causal.py` / `priority.py` / `serial.py` |
| 多角色会议运行时 | `conversation/extension/meeting/`（MeetingRuntime） |
| 角色准入账本 | `conversation/runtime/role_runtime.py`（pending / ticket / active Turn） |
| 回合执行 | `conversation/runtime/turn.py`（叫号后的 Turn） |
| 执行机制包 | `conversation/runtime/`（runtime / role_runtime / turn / output / views） |
| 静态角色域 | `conversation/role/` |
| 角色修改命令 | `conversation/role/types.py`（字段级 RoleUpdate / RolePatch；RoleCard 字段常量与 RolePatch 构造辅助都在这里） |
| 角色域门面 | `conversation/role/manager.py`（RoleManager） |
| 类型枢纽 | `conversation/role/types.py`（共享基础）+ `conversation/types.py`（中性数据/接缝） |
| 根模块 | `conversation/` 的 types / actions / turn_events（合同）+ effects（共享机制）；工具注册与执行在 `role/agent/tools.py`，持久记录统一走 `role/protocols.py` 的 StoreProtocol 与 `role/store/record_store.py` |
| 复杂扩展 | `conversation/extension/`（装配期由 Pipeline 选类） |
| 导入边界护栏 | `tests/functional/test_architecture.py` |

## 1. 设计原则（改动前必读）

1. **游戏权威**：角色获取信息的唯一正规途径是外界；传不传、传什么、是否直接对话由游戏决定。
2. **核心简单**：默认不判断语义、不传播、不排序、不记忆；只做机制与数据完整性。
3. **扩展不能更难**：常见功能必须能用插件实现；做不到时先补**通用接缝**（§6），
   不往核心塞语义。
4. **无去重**：消息重复/丢失由开发者的建图与输入设计负责。
5. **类型最小可见**：内层专用类型不外露；上下层共用的类型定义在下层
   （role 与 conversation 共用归 role，conversation 与适配器共用归 conversation）；
   依赖只允许上层 → 下层，适配器只 import 合同模块，读写仍走门面与 effect。
6. **无向后兼容**：可以直接重命名/删除；同步更新 examples、tests、文档。
7. **真实模型密钥只走环境变量**：`NPC_LLM_BASE_URL` / `NPC_LLM_API_KEY` /
   `NPC_LLM_MODEL`，禁止硬编码。
8. **稳定机制用字段，开放内容用 data**：角色 id、投递、回合身份等稳定变量
   直接声明；游戏新增的信息、角色变量与插件语义进入开放数据袋，不预设内容分类。

### 1.1 用组件需求矩阵判别“核心是否够用”

“主体最简”不等于代码最少或入口最少，而是**保留组合所需的稳定机制，同时让功能扩展只改自己的文件**。
判别时先列出功能需要的组件，再决定组件属于核心、插件、角色钩子还是 extension。
本项目只有七类稳定组件：

| 编号 | 组件 | 归属 | 主要位置 |
|---|---|---|---|
| 1 | 激活与准入（Effect 裁决、pending、取餐票） | 核心 | `runtime/role_runtime.py` + `activation/` |
| 2 | 调度与回合执行（FIFO + N 槽、Turn 提交/交付） | 核心 | `scheduler/` + `runtime/turn.py` |
| 3 | 节点操作通道（Effect 投递与 handler 分发） | 核心 | `runtime.deliver_effect` + `effects.py` |
| 4 | 图路由与传播（出边、权限、可见性、speech） | 可组合插件 | `graph/` |
| 5 | 调度规则组合（ORDER/READY） | 可组合插件 | `scheduler/rules.py` + causal/priority/serial |
| 6 | 记录与历史投影（StoreProtocol、RoleStore） | 核心基础设施 | `role/store/` + `role/services.py` |
| 7 | 只读视图与观测（PluginViews、EventStream） | 核心基础设施 | `runtime/views.py` + `turn_events.py` |

常见需求的组件组合：

| 功能 | 需要的组件 | 结论 |
|---|---|---|
| 新 effect kind（如 `update_card`） | 3 | 插件注册 |
| 新激活策略（阈值、冷却） | 1 | 插件注册 / 角色级覆盖 |
| 定向发言、通道权限、可见性 | 4 | 默认组件或插件 |
| 因果先后、优先级、全局单飞 | 5 | 默认组件或插件 |
| 记忆检索、关系摘要 | 角色上下文端口（非 runtime 组件） | 开发者 contributor / role hooks |
| 新模型格式 / 结果路由 / 工具网关 | 角色能力端口（非 runtime 组件） | 装配期注入 |
| 插件状态与观测 | 7（事件 + 只读视图） | 插件订阅 + 自建侧表 |
| 会议、审判、拍卖 | 1–7 + 替换入站/会话生命周期 | extension |
| 替换提交/交付顺序或调度器结构 | 重写 2（可能连带 7） | extension |

编号只表达依赖关系。新增能力时用以下问题检查设计：

1. **核心是否过简**：删除某机制虽能减少代码，但是否迫使每个插件重复保存状态、解析魔法字段或绕过公开接口？
2. **接缝是否归位**：横切规则应注册在插件 API，角色上下文/模型/工具规则注册在 role hooks，
   执行骨架变体才使用 extension；不能让插件修改 runtime 或其他插件。
3. **数据是否可组合**：跨层载荷使用明确合同；`meta`/`data` 只承载开放语义，不能成为隐藏控制协议。
4. **实现是否只改自身**：理想插件只新增自己的实现与 setup 注册；若必须改核心，先补通用接缝，
   否则重新判断它是否属于 extension。
5. **核心是否过胖**：可替换语义、默认策略和业务编排不进入核心；核心只保留不变量、数据完整性与固定调用相位。

## 2. 总体分层与边界

### 2.1 由外向内

```text
游戏引擎 / 脚本 / 测试替身
  ↕ GameAdapter（角色视图 + 动作执行；可选生命周期/状态导入导出）
GameSession（游戏接入门面）
  ↕
inbound 适配器                         outbound 分发器
        └──────────→ Pipeline（组合 + 传话）←──────────┘
                              ↕
                  SingleRuntime（唯一对话门面）
                  ├─ graph：基础拓扑 + routing（信息修改）/ propagation（传递）/ subgraph
                  ├─ scheduler：一条 FIFO + N 个匿名执行槽；可选多角色规则默认关闭
                  ├─ RoleRuntime×N：准入账本（pending / ticket / active Turn）
                  │    ├─ Turn：叫号后的执行状态（BUILD → … → SETTLE）
                  │    └─ Role：卡 + 交互历史投影/高水位 + 服务（策略按卡派生）
                  │         └─ RoleAgent：context → provider → ResponseParser → tools → ResultRouter
                  └─ plugins：闸门 / 调度规则 / effect handler / 路由
```

`Graph` 门面内部保存有向边策略；`routing` 修改/过滤边中信息（权限、可见性、定向
受众），`propagation` 从实际执行的 `Say` 生成 speech effects，`edges` 负责方向策略
与增删，`subgraph` 提供会议私有全连接图与剪边覆盖。节点不知道拓扑；Runtime 在
`TurnCompleted` 调 `Graph.transmit_turn`，Graph 组织有向边并交给 propagation 分发，
routing 在分发前修改/过滤信息。
`GameInputPort` 只要求角色视图读取；世界状态读取是可选的 `WorldStatePort` 能力。
外部输入统一构造为 `Effect`，没有单独的感知或状态更新信封。
`GameSession` 是游戏接入门面，`Pipeline` 退居内部组合根；适配器只实现连接契约，
不承载对话语义。

### 2.2 几个容易混淆的概念

| 概念 | 是什么 | 流向 |
|---|---|---|
| **event** | 对 runtime 自身的修改，概念上就是门面方法调用，没有 Event 类 | 直接改 runtime（结构类）或生成 Effect（节点类） |
| **ticket** | 准入账本发出的取餐码；它还不是回合 | RoleRuntime → scheduler 排队，叫号后变成 Turn |
| **pending** | 忙时暂缓的唯一一次激活意图 | RoleRuntime 持有，当前 Turn settle 时结算 |
| **effect** | 角色之间改节点的唯一信息/命令对象 | `deliver_effect` → 目标 `RoleRuntime.receive_effect`；禁止 source==target |
| **turn** | 叫号后从执行到 settle 的一次完整工作 | scheduler grant → BUILD → GENERATE → COMMIT → DELIVER → SETTLE |
| **action / Say** | 回合结束后交给游戏执行的输出 | `outbound` 分发器 → `GameOutputPort` |
| **tool** | 回合内 LLM 调用的只读能力 | role agent 循环 → `ToolGateway` → `ToolResult/None` 回填模型 |
| **record / history / LLM message** | `Record(seq,kind,data)` 是权威有序记录；`HistoryEntry` 是角色知识投影；`Message` 只是模型请求消息 | Store 不解释 kind/data；history 由 projector 重建并由 contributor 渲染 |

要点：**激活不等于运行；ticket 不等于 turn；effect 改其他角色，action 驱动外部游戏，
tool 在回合内调用，say 是文本输出**。这些概念不能互相替代。

### 2.3 依赖方向（由架构测试守护）

| 模块 | 允许依赖 |
|---|---|
| `pipeline/` | conversation 合同模块 + runtime 门面 + 插件/角色装配 API；不直接 import graph/activation/scheduler 实现 |
| `interfaces/` / `inbound/` | conversation 合同模块 + role 合同模块 + 自身 |
| `outbound/` | conversation 合同模块 + role 合同模块 + interfaces + outbound |
| `conversation/extension/` | 合同模块 + role 合同模块 + runtime 基类/执行机制 + scheduler 策略模块 + graph 作用域（subgraph；不含 graph 通信实现） |
| `conversation/` | conversation 合同模块 + role（不依赖 interfaces/inbound/outbound/pipeline） |
| `conversation/role/` | 仅 role 自身（不依赖 conversation 其他模块） |

依赖方向只有一条：**上层 → 下层**。`pipeline`（最外层）→ `interfaces/inbound/outbound`
→ `conversation` → `role`（最内层）。下层不得 import 上层；上下层共用的类型定义在
下层：role 与 conversation 共用归 role，conversation 与适配器共用归 conversation。

适配器可以 import **合同模块**来构造和读取数据，但不得 import **实现模块**
（runtime / role_runtime / turn / role 实现 / plugins 等）；游戏读写入口仍是
`runtime.py` / `session.py`，角色域入口是 `role/manager.py`。合同模块只依赖自己
所在层及更下层（TYPE_CHECKING 的纯类型导入不计）。

对话层内部：`graph` 与 `scheduler` 两两不依赖，也不依赖 runtime 执行机制 / plugins；
`role` 是最内层合同来源，graph/scheduler/plugins 只可读取 role 合同模块，不依赖
role 实现。`plugins` 不依赖 runtime 执行机制（runtime import plugins，反向会循环），
可用 conversation 合同模块 + role 合同模块 + `role/agent/tools.py` + scheduler 规则合同。`extension`
依赖 runtime/scheduler 包、graph 作用域与合同模块（架构测试允许整个 runtime/scheduler
包与 `graph/subgraph.py`，不允许 graph 通信实现）；runtime/plugins 永不 import extension。
执行机制统一收在 `conversation/runtime/`，护栏按 runtime 包前缀守护。

### 2.4 跨层读取规范

- 同层内部可以直接读数据；跨层读取只能调用目标层公开的管理者/查询接口。
- **role 域**：`Role` 是单角色状态与不变量所有者，并直接实现字段级修改命令；
  上下文、模型、记录、钩子与工具等依赖由构造方直接注入 `Role`，回合
  通过内部 `RoleAgent` 执行；`RoleManager` 是角色目录、生命周期与唯一跨层门面，
  `RoleStore` 负责角色记录的加载、重放与提交。runtime 只持有 `RoleManager`，
  通过 `view(RoleViewOptions)` 读取活角色（历史与记录按需附带），通过 `records` 读取
  含已关闭角色的审计记录，通过 `apply`（字段补丁）写入，不获取活 `Role` 或原始
  `StoreProtocol`；单角色不变式仍由 `Role` 保证。节点内效果处理器在 RoleRuntime
  的串行入口中调用管理器命令。
- **plugins**：角色读 `RoleView` 快照（`runtime/views.py` 的 `RoleViews`），全量历史用
  `RoleViews.history()`，角色已知游戏视图用 `PluginViews.game.role_view()`；
  effect handler 通过 `EffectTarget.role_view/record_observation/update_card` 使用窄接口，
  运行时读 `runtime/views.py` 的 `RoleRuntimeView`（含 `current_ticket`）。没有第二种“只读角色”包装。
  `update_card` 只是卡字段的便捷入口，内部只调用 `RoleManager.apply`；目标角色有活跃
  Turn 时只登记待提交更新，Turn settle 后按到达顺序应用；`record_observation` 仍立即
  写入，Turn 内 view 的 card/configs 是稳定快照。运行期管理性卡更新
  （`update_role_card`）同样经过目标 `RoleRuntime.update_card`，不直接调用
  `RoleManager.apply`；manager 直连只用于离线恢复/重建。
- **pipeline**：只装配与传话，不返回活 `Role`；观察走公开查询。
- 测试与场景同样通过公开查询观察。

## 3. 合同、类型与代码规范

### 3.1 类型归属

| 位置 | 内容 |
|---|---|
| `conversation/role/protocols.py` | 角色层接口总入口：StoreProtocol、RoleStoreProtocol、ContextProtocol/ContextRolePort/ContextContributor、ProviderProtocol/StreamingProviderProtocol、ResponseParser/SayProjector、ResultRouter、ToolGateway、AgentTurnHost、SayDeltaPort、RoleHooksPort 与六个 hook 回调、EventSink；实现仍在各子文件夹 |
| `conversation/role/types.py` | 角色层共享数据合同：Record、RoleCard（内容、内容字段常量、tuple 字段常量）、RoleState（card/configs/history/last_seq）、RoleView（card/configs/turn_count/last_seq；history/records 按 RoleViewOptions 填充）、RoleViewOptions（history/records 读取范围）、RolePatch（纯 RoleUpdate 集合；`from_card_mapping` / `history_append` 构造命令）、RoleUpdate（field/value；history 也是字段更新）、HistoryEntry、Message、LLMRequest/LLMRequestOptions/LLMResponse/LLMStreamChunk、ContextBlock/AssembledContext、ToolCall/ToolResult、ModelResponse、TurnToken/TurnPhase、TurnProduct/RuntimeCommands/AgentTurnOutcome 与 role 自产事件；trigger_text 统一渲染开放触发载荷，strip_code_fence/to_jsonable 提供文本围栏与 JSON 投影 |
| `conversation/role/hooks/hook_bus.py` | 通用 HookBus（observe/transform/gate），由 EventStream / BoundaryHooks / RoleHooks 分别复用；事件名称映射归 EventStream |
| `conversation/types.py` | runtime / 插件 / 适配器共用的中性数据、事件总线、接缝载荷与准入投影：EventStream/EventStreamView、GameView、Activation/ActivationDecision（activate/replace/reason）/ActivationStrategy、Effect/EffectCodec/EffectResult/EffectDrop/EffectReceipt、EffectTarget、InboundDrop、GameResponse/ActionDispatchError/OutputSink、TurnResult/RuntimeResolution/TurnOutput、AdmissionTicket/PendingActivation/SlotState、PreparedTurn、ActivationContext 等；Effect 是外部输入与节点操作的唯一合同，effect_turn_id / internal_cancel 提供效果回合与内部取消的共享构造，permission_for 统一精确/通配权限查找；role 不 import 本合同 |
| `conversation/effects.py` | 效果机制与默认效果实现：EffectRegistry/GenericEffectCodec、EffectGuardPlugin、install_card_updates |
| `conversation/actions.py` | 文本通道 `Say` + ActionCodec/DataclassActionCodec + 开放动作注册表 + 默认动作内容 Emote/MoveTo；role 只依赖 schema 协议 |
| `conversation/runtime/views.py` | 插件只读端口、records 接口与投影：RoleViews / RoleRuntimeView / TopologyView / SchedulerView / PluginViews |
| `conversation/turn_events.py` | runtime / 插件 / 适配器订阅的观测 schema；role 自产事件从 `role/types.py` 汇入 TurnEvent 联合，`TURN_EVENTS` 保留为事件目录 |
| `conversation/role/role.py` | 单角色主对象：card / history / 开放 configs + 高水位；运行依赖交给内部 RoleAgent，自身保留 records/role_store/tool_gateway/response_parser 等提交与 schema 引用；字段级 apply_patch 入口；历史只追加 |
| `conversation/role/services.py` | Role 写侧实现：字段事务、快照/恢复/重建与历史投影；不持有状态、不新增门面 |
| `conversation/role/manager.py` | 角色域唯一门面：目录、生命周期、apply、共享 hooks 与 role_factory 构造；打开时从 RoleStore 取得状态，关闭不 flush |
| `conversation/role/store/role_store.py` | RoleStore：角色记录编码、role_opened/role_snapshot 初始快照、load 重放、历史重建与原子提交；不持有活 Role |
| `conversation/role/agent/agent_loop.py` | AgentLoopResult、只读工具循环与降级 |
| `conversation/role/agent/streaming.py` | 可选 StreamingCompletion：消费 provider 增量、投影台词，并向 agent loop 暴露部分文本 |
| `conversation/role/agent/tools.py` | 工具实现中心：ToolDefinition / ToolRegistry / schema 校验、工具消息回填、文本工具信封与输出预算；ToolGateway 接口在 `role/protocols.py`，agent 是唯一执行消费者 |
| `conversation/role/agent/role_agent.py` | RoleAgent 回合引擎：context → provider → parse → tools → ResultRouter |
| `conversation/role/context/builder.py` | ContextBuilder 组装：从 `ContextSources` 取有序来源、渲染消息、追加临时块与调用可选压缩相位 |
| `conversation/role/context/sources.py` | 来源定义与管理：ContextSources 注册/撤销、按 `ContextPolicy` 过滤与同层排序；来源类只提取数据，`dialogue_sources` 提供默认目录 |
| `conversation/role/context/render.py` | 纯渲染函数：系统指令、世界观、角色卡、秘密、目标、历史、游戏视图与结构化角色状态；不定义来源身份、不注册来源 |
| `conversation/role/context/trigger.py` | 本轮触发处理：尾部消息渲染，以及隐藏触发观察的历史投影视图 |
| `conversation/role/context/compaction/compact.py` | 压缩定义与主流程：`CompactionRequest(history, max_chars, options)`、`CompactionStrategy`、`compact_history` 与错误 |
| `conversation/role/context/compaction/strategy.py` | 具体压缩策略：按字符预算、按最近轮次保留，以及共享的轮次切分 |
| `conversation/role/context/compaction/validation.py` | 结果适配与校验：把策略输出归一为 `Message` 元组并检查历史预算 |
| `conversation/role/store/record_store.py` | MemoryRecordStore / JsonRecordStore：最小有序记录实现，只认识 seq/kind/data |
| `conversation/scheduler/rules.py` | SchedulerRule 协议 + FifoRule/CompositeRule + ORDER/READY 策略类型 + causal/priority/aging/serial 安装入口 |
| 实现模块内部 | 只在该产出文件里使用的 DTO 与机器（如 TurnState/Turn、OutputGateway） |

role 层职责按所有者放置：跨子域共享数据进 `role/types.py`；能力协议与内部端口
统一进 `role/protocols.py`；Role 的写侧实现进 `role/services.py`。单一能力专属的
请求/响应、错误与选项留在该能力包，外部只从 `role/protocols.py` 看到固定接口。
来源名与来源专属选项由来源实现自己拥有。hooks 的引用次数不把类型提升到 role
层共享合同；Protocol/ABC 不得散落在实现文件中，由架构测试守护。

role 子包按“中心文件 + 功能文件”组织：中心文件只保留固定生命周期、窄能力端口和
结果校验；具体策略放进该子包下的功能文件或子目录，能力默认关闭、由装配方显式
注入。模块专属新功能优先扩展现有接口属性或中心类，不为每个功能新增 Protocol 类型。
接口统一从 `role/protocols.py` 导入；除组合根（`pipeline/assembly.py`、
`pipeline/presets.py`、`studio/`）与测试显式装配默认实现外，其他核心代码不直接
引用具体实现。`hooks/` 只保留通用注册与相位总线，不再设置 `hooks/defaults/` 功能仓库。

适配器可 import `role/types.py`、`conversation/types.py` 等合同模块构造/读取数据，
但不得 import 实现模块。插件不能 import runtime，所以 EffectResult / ActivationContext /
ActivationContext / ActivationDecision 等接缝载荷留在 `conversation/types.py`。

类型归属服从依赖方向：**共用类型放更低层**。role 与 conversation 共用的类型在
`role/types.py`，由 conversation 反向 import；conversation 与适配器共用的类型在
`conversation/types.py`。role 通过 `role/protocols.py` 的 EventSink 与
ToolGateway 使用内部能力，不 import conversation 实现。

### 3.2 主要合同

- `Activation`：激活三态 `NEVER` / `AUTO` / `FORCE`。NEVER 只记录观察，不开回合、
  不调模型（默认，零 token 开销）；AUTO 先过全局硬闸门，再执行角色级策略；
  FORCE 必须开工，跳过激活策略，忙时直接按顶替处理。
- `ActivationDecision(activate, replace, reason)`：一次激活裁决与可观测原因。
  `activate` 决定是否开工；忙节点上 `replace=False` 暂缓为可选 pending，
  `replace=True` 按顶替处理，且 `replace` 只能在 `activate=True` 时出现。
  `ActivationStrategy` 是接收 `ActivationContext`、返回该决策的可调用合同。策略
  非法返回值或异常按否决处理；链聚合 deny-wins，其次顶替，最后普通激活。默认
  策略绑定所有未覆盖角色，角色级策略通过 `set_role_activation_strategy` 覆盖；
  `register_activation_policy` 注册的是全局硬闸门。数值阈值只能存在于策略内部，
  不进入裁决合同。
- `Effect(source_id, target_id, kind, data, message_role, activation, reason, meta)`：
  外部输入与节点之间修改状态、交流或请求工作的唯一数据合同。`source_id` 为空表示
  管理者/外部来源，否则是角色节点；核心内置 kind 只有 `perceive` / `cancel`。`data`
  给 handler 与触发文本，`meta` 给调度/插件；`activation` 始终非空且默认 `NEVER`，
  `message_role` 由投递方声明输入应呈现为 user 还是 system，核心不推断信息类别。
  handler 接收窄 `EffectTarget`（只读角色视图、观察记录、白名单卡更新与取消），
  不暴露活 `Role`，可同步或异步返回 `EffectResult(request_work, ...)`。角色不能把
  effect 指向自己；`source_id == target_id` 在投递入口以 `self_target` 拒绝。
- `EffectReceipt(accepted, reason, turn_result)`：可信 `deliver_effect` 的回执。
  accepted 只表示 handler 受理，不表示一定启动回合；激活闸门否决时
  `accepted=True` 但 `turn_result=None`（reason=`gate_rejected`）。defer/replace 的
  调用方回执在 pending 真正结算后落地：合并为
  None，出票则为真实回合结果。handler 异常被隔离为 `accepted=False/reason=handler_error`，
  不会截断已提交回合的输出。Turn 内发送 effect 使用 `wait=False`（只取受理回执），
  外部 perceive 默认等待回合结果。
- `EffectDrop(effect, reason)`：输入或路由中间件带原因丢弃 Effect；返回 None 则记录
  `route_drop`，中间件异常则记录 `route_middleware_error`。
- `InboundDrop(event, reason)`：入站中间件对任意信号的通用丢弃结果，不是节点操作。
- `AudienceResolver`：可调用的受众解析契约，把 `EngineEvent.audience` 解析为收件角色；
  广播适配器只负责展开。
- `GameAdapter`：游戏适配器的最小必需能力（角色视图 + 动作执行）；世界状态、
  生命周期与 `GameStatePort` 导入导出保持为可选协议。
- `GameSession`：面向游戏的统一门面，负责引擎事件适配、提交、角色生命周期与查询；
  `events` 只返回 `EventStreamView`，外部不能伪造提交事实。`build_game_session`
  提供常规装配入口，高级接入仍可直接使用 `Pipeline`。
- `ActionResult(ok, reason, handle, data)`：游戏动作执行回执；`ActionRejected.reason`
  保留拒绝原因，`ActionExecuted.handle/data` 保留外部句柄与结构化结果。
- `GameStatePort`：可选的游戏状态导入导出；框架只拥有调用时机，不规定存档格式。
- `ActionCodec` / `EffectCodec` / `ToolDefinition`：动作、可声明效果与工具的解析、
  校验和 schema 由注册项自己拥有，核心解析器只分发。
- `Effect` 作为外部输入：内容、激活原因文本与新增变量全部进入开放 `data`；`meta`
  透传给调度/插件，不写入历史。`activation` 默认 NEVER（只记录），`message_role`
  默认 system，由输入方显式选择 user/system。门面 `perceive_role` 默认 AUTO
  （廉价闸门裁决），`direct_event` 助手默认 FORCE + user（直接对话必须回应）；
  广播 `EngineEvent` 默认 NEVER + system，需要响应时显式标 AUTO/FORCE。
- `HistoryEntry(kind, payload, source_id, message_role, turn_id, recorded_at,
  seq, meta)`：角色交互历史投影；`seq`
  就是对应 `msg_append` 的全局记录序号（允许空洞），不是独立计数器。
  observation/dialogue 只是内部记录类型，不是游戏输入分类。
- `PendingActivation(trigger, meta, observation_seq, required, reason, enqueued_at,
  future)`：忙时唯一暂缓意图；`required=False` 时可在 settle 按知识
  水位合并，`required=True`（强制/顶替）必须跑。
- `Message(role, content, tool_calls, tool_call_id)`：纯 LLM 请求消息，由 contributor
  从历史与当前触发载荷渲染。
- `RoleCard` 保留默认对话字段，同时提供开放 `data`；自定义角色变量与卡更新进入 `data`。
- `ContextPolicy` 保留通用裁剪、`allowed_sources` 与层内排序 `source_order`；
  来源专属参数进入 `options`。
- `ToolPolicy` 固定白名单、`max_rounds`、`max_calls_per_round`、单次超时与开放 `options`；
  `max_rounds=0` 同时关闭工具声明与执行；单批超额调用回填 `tool_batch_limit`，不执行工具。
  `after_parse` 可以改写调用，但必须保持唯一非空 call_id，文本工具信封按改写后的响应重建；
  `before_tool_call` 收到调用快照，不能改写待执行参数。
- 内部 `ContextContributor` 与 `Pipeline.register_context_source` 只供开发者
  装配长期来源；不作插件协议。`ContextProtocol.add_block` 只接收一次性静态块，
  不改 Context 状态。同层先按策略 `source_order`，再按来源 `order`、注册顺序排序，
  未声明 `order` 的来源默认排在该层最后。`StabilityTier` 固定为 STATIC / SLOW /
  APPEND_ONLY / VOLATILE 四层；TRIGGER 是 `AssembledContext.trigger` 的尾部消息
  （由 `render_trigger` 生成），不是可注册的层级。层是稳定性契约而非消息角色；
  新增来源只能选择现有四层，不能跨层移动。
- `ContextBuilder.compact` 是显式压缩相位；未注入 compactor 时不裁剪。策略只接收
  `CompactionRequest(history, max_chars, options)`（唯一 APPEND_ONLY 块）并返回替换后的
  历史元组，看不到 system、SLOW、VOLATILE 与 trigger。builder 计算“总预算 - 非历史层”
  的历史预算；非历史层超预算直接失败。压缩是 prompt 视图操作，不修改 Role.history
  或 Store。
  `AssembledContext(blocks, trigger)` 的 messages 由 blocks 顺序拼接并追加
  trigger 派生，避免消息与块两份状态不一致。
- `LLMRequest(messages, model, temperature, max_tokens, timeout_seconds, tools, data)`：
  单次模型请求；model/max_tokens 是显式路由与输出预算，data 是 provider 专有扩展，
  核心不解释。`LLMRequestOptions` 是 `before_llm_request` 的唯一载荷，只包含路由与
  执行参数，不包含 messages，避免 hook 改写实际 Prompt 后与 ContextBuilt/路由上下文不一致。
- `LLMResponse` 是完整响应；`LLMStreamChunk(text, response)` 是可选流式块，文本增量
  只用于提交前投影，最后一个块的完整 `LLMResponse` 才是解析、提交与记录依据。
  `StreamingProviderProtocol.stream` 由 `OpenAICompatProvider` 实现；Routing/Retrying
  在内部不支持流时退化为单个完整块，流式路径不重试已开始的输出。
- `SayStreamProjector.feed(delta)` 由 `ResponseParser.stream_projection()` 提供：默认解析器
  在纯文本直接输出，在 JSON 信封只提取顶层 `say` 字符串并完整解码转义；动作、效果、
  角色更新和未知字段不预览。`SayDeltaPort.say_delta` 是 RoleAgent 到 Turn 的窄投影口，
  输出失败不阻断模型生成。
- `ModelResponse(say, actions, effects, role_updates, tool_calls, data)`：模型格式解析后的中间响应；默认 JSON 只含已声明顶层字段，未知字段拒绝；`role_updates` 是字段级 RoleUpdate，字段白名单由 Role 在提交时校验；
  actions/effects 仍是原始规格，tool_calls 只存在于 RoleAgent 工具循环，data 保留
  新协议的开放字段。`ResponseParser` 同时拥有 schema 与 parse，纯文本默认作为 say；
  parser 与 `ResultRouter` 由装配期注入，不属于 RoleHookAPI 的相位覆盖栈。
- `GameResponse(say, actions)`：Runtime 完成动作解析后交给游戏的最终输出，不携带
  effects/tool_calls，避免本地语义与对外命令再次混淆。
- `TurnProduct(role_patch, runtime)`：Role 与 Runtime 的唯一跨层结果合同。
  `RolePatch(updates)` 是字段级 RoleUpdate 的原子集合，history 也通过
  `RoleUpdate("history", ...)` 表达；提交后返回的 history 更新带真实 seq。
  `RuntimeCommands(say, actions, effects)` 包含交给 Runtime 的外部命令规格。
  COMMITTING 由 `RoleManager.apply` 调用 `Role.apply_patch`，DELIVERING 只消费
  Runtime 已解析命令。
- `RoleUpdate(field, value)`：字段级修改；field 直接对应 Role 的直属属性。
  写入范围由 Role 校验，history 只追加；`RoleManager.apply(RolePatch)` 是唯一写入口。
- `RoleError`：角色域错误基类；`TurnAbortedError` / `ResponseParseError` /
  `RoleUpdateError` 等派生；压缩模块内的 `ContextCompactionError` 同样继承它，
  插件可自定义子类。
- `TurnToken(turn_id, role_id, turn_seq, generation)`：回合身份；generation 只淘汰
  本节点旧回合。
- `AdmissionTicket(role_id, token, trigger, observation_seq, meta, enqueued_at)`：
  准入账本交给调度器的取餐票；叫号前还没有 Turn。`ticket_id` 与 token.turn_id
  共享同一字符串；`observation_seq` 是触发观察的 history 序号，供 BUILD 从历史
  投影中排除重复输入；`enqueued_at` 使用单调时钟，供 aging 按实际等待时间排序。
- `TurnPhase`：IDLE → BUILDING_CONTEXT → REQUESTING_LLM → PARSING → READY →
  COMMITTING → DELIVERING → SETTLING；COMPLETED/ABORTED 为终态。
- `AgentTurnOutcome`：RoleAgent 的产物（TurnProduct、ModelResponse、上下文块与指标）；
  提交与交付由 Turn/OutputGateway 完成。tools 只读，不产生工具副作用事实。
- `PreparedTurn`：持有 TurnProduct 的提交前完整回合；S11 策略可改写整个产品或拒绝，
  但不得改写 role_id/token/ticket 等回合身份。
- `RoleHookContext`：角色钩子只接收 TurnToken；role_id/turn_id 由 token 派生，
  避免重复身份字段。
- `ResultRouteContext`：路由模型结果时的只读上下文；role_id 由 token 派生，
  包含 token、trigger、role_view 与完整 assembled_context。
- `ToolLoopState`：当前响应与本批工具交换；`tool_loop_continue=False` 时结束工具循环。
- `TurnResult(role_id, response, executed, blocks, turn_id, turn_seq, spoke,
  metrics, effects, knowledge_upto)`：对外回合结果与 `TurnCompleted` 载荷；
  `knowledge_upto` 记录本回合实际看到的知识序号。

### 3.3 命名约定

- `Effect`：角色之间改节点的统一命令；`EffectResult(request_work, reason, detail)`
  是 handler 返回值（只表示是否请求进入激活裁决）；禁止自目标。
- `Effect` 外部输入：稳定控制字段与开放 data 分离；不存在单独的感知信封。
- `AdmissionTicket`：准入账本交给调度器的取餐票；叫号后由 `Turn` 消费。
- `PendingActivation`：忙时唯一暂缓意图；由 RoleRuntime 持有，不归插件。
- `TurnToken`：回合身份；`TurnState`：活跃 Turn 内部的执行态。
- `TurnPhase`：单回合观测相位；`SlotState`（types.py）：角色账本只读投影
  （idle/pending/queued/running）。
- 没有 `TurnRequest`、`ReplaceContext`、`TurnRunner` 这些旧名；没有
  flow/epoch/barrier 时序机。

### 3.4 字段、方法与 docstring

- **属性排序**：身份 → 少变属性 → 可空属性 → 默认功能属性 → 插件扩展属性。
  带默认值字段不能排在必填字段前；必要时用 `kw_only=True`。字段顺序首先是阅读顺序。
- **方法排序**：构造 → 身份 → 接线 → 执行 → 写 → 读 → 持久化/管理。
- **生命周期成对相邻**：open/close、load/save、on_X/X、request_abort/reset_abort 等。
- **helper 靠近调用者**：私有辅助方法紧挨使用它的公开方法。
- **每个定义都要 docstring**：模块开头用几行精确概括职责、边界与关键不变量，
  不做文件清单，也不重复文件名；类、函数、方法（含私有）至少一行说明。
- **docstring 长度服从理解成本**：一眼能理解的简单定义用一行；复杂机制、
  精心设计、状态机、取消/提交边界或隐藏约束必须用多行解释 why、相位与失败语义，
  不能为了统一单行而丢失关键设计信息，也不要逐句复述签名。
- **注释默认从无**：只有隐藏约束、反直觉顺序或具体故障 workaround 才写行内注释，
  且只解释 why；docstring 已说明的内容不重复写成注释。
- 调整顺序时同步更新所有构造点、测试与文档。

### 3.5 文件命名

- 文件名描述内容，不描述流程阶段：`role_agent.py`（不是 turn.py）、
  `precommit.py`（不是 gates.py）、`causal.py`（不是 ordering.py）。
- 同一层内的实现文件 basename 唯一，避免 `ports.py` / `turn.py` 这类散落同名。
- `api.py` 与 `types.py` 是按层命名的公开入口/类型枢纽，允许跨目录同名；
  归属由所在目录表达（如 `plugins/api.py`、`interfaces/api.py`、`role/hooks/api.py`）。
- 测试场景名必须能独立辨认，不能只沿用插件名。

## 4. runtime 执行机制

### 4.0 先看餐厅比喻：激活 ≠ 运行

把角色想成一家餐厅的顾客：

- **有钱（激活请求被接受）**：只说明它想吃，不等于能坐下吃。
- **取餐码（AdmissionTicket）**：它进入全局调度器排队；这时还没有 Turn。
- **叫号（scheduler grant）**：调度器告诉它可以取餐；RoleRuntime 在此创建 Turn。
- **拿筷子（Turn.BUILD）**：叫号后才组装上下文；排队期间到达的观察此时才被看到。
- **吃饭（GENERATE / REVIEW / COMMIT / DELIVER）**：模型生成、提交、交付。
- **吃完离桌（TurnSettled）**：Turn 真正结束，RoleRuntime 才放行下一张票。
- **等这桌吃完再上（pending）**：角色级唯一的暂缓意图；当前 Turn 已经看到该
  观察时，settle 时按知识水位合并掉，不重复开回合。
- **传菜口（effect）**：只能端给别的角色；`source_id == target_id` 直接拒绝，
  没有“端给自己”的边。

一句话：**RoleRuntime 管准入（有没有钱、有没有票、下一号何时放），Scheduler
管叫号，Turn 管吃饭（执行与结算）**。RoleRuntime 不能自带调度器；Turn 也不能
直接向调度器要票，新工作必须回到 RoleRuntime 申请。

### 4.1 单角色门面

`SingleRuntime` 是单角色对话的对外门面；多角色会话由 `MeetingRuntime` 在其上编排。
游戏接入方应优先使用更外层的 `GameSession`，由它封装 `Pipeline` 与输入适配器。方法分四组：

- **结构类 event**：`open_role` / `close_role` / `update_edge` /
  `set_scheduler_base_components` /
  `set_scheduler_plugin_components` / `register_inbound_handler`。
  直接改 runtime 自身。
- **节点类 event**：`perceive_role` / `cancel_role` / `update_role_card` /
  `deliver_effect` / `submit` / `submit_batch`。生成 Effect 交给目标节点。主动发起只是带目标文本的
  普通 perceive Effect，不另设门面或意图分类。
- **投递与查询**：`deliver_effect`（唯一投递路径，先拒绝自目标、再过路由中间件，
  返回 EffectReceipt；`wait=False` 供 Turn 内只发送）、`wait_idle`、
  `get_role_view` / `get_role_history` / `get_role_records` / `list_role_ids` /
  `list_role_runtimes` / `snapshot`。`get_role_records` 返回角色权威记录流，不暴露活 Role。
- **令牌**：`new_turn_token`；序号只做观测戳与稳定排序，无因果语义。
- **准入投影**：`RoleRuntime` 的 `slot_state` 为 idle / pending / queued / running；
  `pending` 不占调度，queued 表示已持票等叫号，running 表示活跃 Turn。

`update_edge` 由 Runtime 转给 `Graph`；`Graph` 只改拓扑并发 `EdgeChanged`，
权限丢失等取消动作由 `ChannelRouting` 订阅后自行投递 cancel effect。入站 boundary gate 由 Pipeline 注入 runtime，
所有 submit/perceive 路径都先过 gate；边界闸门必须返回 bool，None/0/异常均按拒绝处理。
`close_role` 先禁止新输入、清 pending、撤排队票，默认 drain：
让活跃 Turn 完成提交/交付，超过 `drain_timeout` 才强制取消；归档成功后才拆除
拓扑与 Runtime，失败时重新启用节点（已清除的 pending 与排队票不恢复）。
`SingleRuntime.close` 使用 `drain=False`
避免整体退出被单个模型请求拖慢。
取消期间若排队票或活跃 Turn 已提交，按实际 Turn 发 `CompensationNeeded(close_postcommit)`。
`SingleRuntime.close` 先取消并等待插件后台任务，再批量关闭角色与调度器；
`GameSession.stop` 按 wait_idle → runtime close → preset close → adapter stop 的顺序清理。

SingleRuntime 私有持有 `Graph`、`ActivationBindings` 与 `Scheduler`；创建角色时把
`RoleActivation` 与调度器注入 RoleRuntime，自身不解释全局/默认/角色策略的合并。
Runtime 在 `TurnCompleted` 调用 `Graph.transmit_turn`，在 `TurnAborted` /
`TurnSettled` 调用 `Graph.finish_turn`；Graph 组织有向边，propagation 只使用
runtime 提供的 delivery port 分发，不自行创建后台任务。
Pipeline 只调用 runtime 的 `update_edge` / `install_graph` / `install_activation` /
`install_causal` / `install_priority` / `install_aging` / `install_serial` 等门面，
不直接 import 这三类实现。scheduler 的安装函数集中在 `scheduler/rules.py`。

Pipeline 对外提供同名薄封装（`submit` / `submit_batch` / `perceive_role` /
`open_role` / `close_role` / `update_edge` / `enable_channel_permissions` /
`direct_speech` / `set_channel_permission` / `cancel_role` / `deliver_effect` /
`set_default_activation_strategy` / `set_role_activation_strategy` / `wait_idle` 等）。
`GameSession` 对外提供同一组薄封装（含 `register_context_source`），并增加引擎事件
适配与可选状态导入导出。组合根只公开 `events` / `records` / `runtime` / `roles` 四个
装配期访问点（订阅、审计、扩展方法与离线重建）；分发器、边界钩子与各注册表是内部件，
外部经门面方法使用，不直接 reach-in。
`make_role_hooks_api` 在 Pipeline 组合根创建，
runtime 不再装配角色服务。内部 cancel 与缺省外部来源使用空 source，内部取消另带
`meta.runtime_internal=True`，避免与任意角色 id 发生自目标碰撞。节点在获得接收入口
锁后会再次检查 enabled/role 是否存在，关闭期间已排队的 effect 不得继续写入；runtime
关闭后投递统一以 `runtime_closed` 拒绝。

### 4.2 回合生命周期

```text
外部 Effect（原因文本由投递方写入 data）/ 插件 Effect
  → submit 信号先过 inbound middleware + boundary gate（直接 perceive 只过 gate）
  → 目标节点 receive_effect（每节点串行）
  → EffectRegistry 分发 → EffectResult
  → 若请求开工：NEVER 只记录 / AUTO 先过全局硬闸门，再执行角色级策略 / FORCE 跳过；忙时按 decision.replace 暂缓或顶替
  → pending（暂缓）或 AdmissionTicket + TurnToken（取餐票）
  → Scheduler 排队；grant 前没有 Turn
  → 叫号：RoleRuntime 创建 Turn → BUILD：组装上下文并记录 knowledge_upto
  → RoleAgent：context → provider（可选 stream）→ ResponseParser → tools → ResultRouter
  → TurnProduct → PreparedTurn → S11 提交前策略 → 校验 generation
  → Runtime 解析 actions/effects → ResponseParsed（仍为 READY，可取消）
  → 重新校验 generation/abort → COMMITTING：RoleManager.apply → Role.apply_patch(RolePatch) 原子更新 + records append
  → HistoryCommitted(独立 patch 快照/实际 seq/trigger)
  → DELIVERING：发送已解析 effects（wait=False）→ OutputGateway 交付最终 GameResponse
  → SETTLING：TurnSettled；RoleRuntime 结算 pending，才放行下一张票
```

开启 `stream_say` 且 provider 实现流式、角色未启用工具时，RoleAgent 会在等待完整响应
期间把增量台词投影给游戏；动作、效果与角色补丁不预览，仍在完整解析/提交后处理。
工具启用时整段响应缓冲，避免工具循环把中间文本提前外泄。提交前中断（取消、关闭、
provider/解析失败）时，已经流出的台词不会撤回：provider/解析失败转为部分正常回合，
显式中止则通过 `PartialTurnCommitted` 写入最小历史；precommit 拒绝与提交失败不补写。

`turn` 不是“排队中的请求”，而是叫号后的执行生命周期；相关类型各司其职：

- `TurnToken`：身份与准入代号；
- `AdmissionTicket`：叫号前的工作凭证；取消它不会产生 Turn；
- `PendingActivation`：忙时唯一暂缓意图，由 RoleRuntime 持有；
- `TurnState`：活跃 Turn 内部 phase/令牌/任务/中止标志；
- `Turn`：执行状态唯一所有者（BUILD → … → SETTLE）；
- `AgentTurnOutcome`：RoleAgent 的产出；
- `TurnResult`：对外可观测结果（含 `knowledge_upto`）；
- `TurnPhase`：单回合粗粒度观测。

### 4.3 单票、pending 与数据完整性

- 节点状态：idle / pending / queued / running。pending 是有工作意图但未持票；
  queued 是已持票等叫号；running 是活跃 Turn。
- 新激活到达忙节点：按 `ActivationDecision.replace` 处理。`replace=False` 时暂缓
  为可选 pending，当前工作不被打断；`replace=True` 或输入 FORCE 时按顶替处理
  （排队票直接换票；活跃 Turn 先完成提交/交付，新意图作为 required pending 在
  settle 后出票，不再中途取消旧 Turn）。Turn settle 时再决定出票还是合并。核心
  不保存工作项。
- 新激活到达非忙节点：直接发票；若已有 pending，则新激活取代 pending。
- 单票单回合是核心 invariant；同角色多请求/排队不交给插件。

数据完整性机制（缺一不可）：

1. **先记录后排队**：观察先追加 `msg_append` 记录并立即提交，请求只是可丢弃工作意图 →
   排队顶替或激活拒绝都不丢已到达信息。
2. **generation**：换排队票/顶替会递增 generation 使旧工作失效；活跃 Turn 不中途
   失效，等旧 Turn settle、新票 admit 时再递增；S11 后、ResponseParsed 异步观察后、
   Role.apply_patch 前重新校验，过期 LLM 结果绝不提交。
3. **每节点接收入口串行**：并发 effect last-wins，账本不被破坏。
4. **原子提交点**：Runtime 命令解析与 ResponseParsed 保持在 READY；重新校验后才进入
   COMMITTING，由 RoleManager.apply 调用 Role.apply_patch。保存失败时撤销卡/配置/历史/seq
   且不发布提交事实，之后才发送 effects 与输出；HistoryCommitted 持独立快照，观察者
   不能修改活角色历史。
   记录追加失败会回滚 card/history/高水位。
5. **ticket 生命周期**：排队票取消只发 TicketCanceled，不产生 TurnAborted；
   发票后尚未入队的票也由账本标记取消，`_execute` 跳过入队并落定回执；
   replace 不再取消活跃 Turn；显式 cancel/close 才按 phase 发 TurnAborted 或
   CancelTooLate。
6. **settle 围栏**：Turn 在输出交付完成后发 TurnSettled；在此之前 RoleRuntime
   不放行下一张票，因此不会出现同角色双回合。
7. **pending 水位**：handler 执行前后比较 `role.last_seq`，任何 effect 新写的观察都带
   实际 seq；Turn 在 BUILD 记录 `knowledge_upto`，settle 时 `observation_seq <=
   knowledge_upto` 的普通 pending 被 ActivationMerged 合并；被更新意图/取消/关闭取代
   的 pending 发 ActivationDropped，从未出票；强制/顶替 pending 必须跑。
8. **补偿事实**：`CompensationNeeded.kind ∈ {output_failed, close_postcommit}`；
   核心只发事实不补偿。tools 只读，改变游戏状态统一走 actions。
9. **投影读**：上下文读 `history_snapshot`；条目 seq 就是 `msg_append` 的全局记录序号。
10. **回执落地**：被换票/取消的 submit 回执以 None 结束；pending 的调用方回执
    在真正出票后落地。调用方取消等待只取消 future，不撤销 required pending 的工作。

`ResponseParsed` 与 `TurnCompleted` 对外发布深拷贝载荷，观察者修改事件不能改写已解析
输出、已提交历史或返回结果。EventStream 发行事件时复用 HookBus 的观察表快照：退订
不会跳过当前事件，新订阅不会接收当前事件。

已交付输出物理上不可撤回；核心只发补偿事实，这是诚实边界。

### 4.4 Scheduler

- 一条全局 FIFO + N 个匿名执行槽（`max_concurrent_turns` 一个旋钮）。
- 调度器只消费 `AdmissionTicket`：发 TicketQueued、叫号（调用 executor）、
  撤销排队票；它不认识角色，也不创建 Turn。
- 插件分别注册 `register_scheduler_order` 与 `register_scheduler_readiness`；
  宿主通过 runtime 的 `set_scheduler_plugin_components` 叠加，`Scheduler` 内部用
  `CompositeRule` 组合：基础规则在前，插件 ORDER 按注册顺序稳定排序，
  READY 全部通过才就绪。
- 单角色默认纯 FIFO、全部就绪；`Scheduler` 可接收可选 `base_rule`，但单角色
  运行时不会创建多角色策略。派发时取排序后的**第一个就绪票**，N 槽并行；
  就绪变化时插件调 `views.scheduler.wake()` 重扫。ORDER 必须返回全部排队票且不能重复，
  非法结果或异常回退当前顺序/FIFO；READY 异常只持留当前票。
- 因果、优先级 aging 与全局单飞分别在 `causal.py` / `priority.py` / `serial.py`；
  `scheduler/rules.py` 集中提供 `install_causal` / `install_priority` /
  `install_aging` / `install_serial`。MeetingRuntime 通过 runtime 的
  `set_scheduler_base_components` 组合因果 READY 与 aging ORDER，并用
  `attach_causal` 绑定策略，不再直接访问 `_scheduler`。
- CausalGuard 在 Effect 路由阶段拒绝因果环；依赖提交后才满足，依赖中止时既有
  工作保持持留，新的依赖工作以 `dependency_aborted` 拒绝；非法 `depends_on`
  在路由阶段以 `dependency_invalid` 丢弃，在 READY 阶段保持持留。
- 换票/取消时 `cancel_queued(role_id)` 原子撤已入队票（无活跃 Turn 的换票路径）；
  发票后入队前的窗口由 RoleRuntime 取消标记覆盖，`wait_idle` 等待对应 `_execute`
  任务落地。
- 调用方取消 `schedule` 会移除尚未叫号的票，不会在后续空槽时幽灵执行；重复票号与
  关闭后的新入队直接拒绝。`Scheduler.close` 取消并等待在途执行器退出。
- `wait_idle`：无运行中 Turn 且无可派发票（插件持留的票不算忙）；runtime 每轮检查前
  让出一拍，使已创建的 `_execute` 有机会把票交给调度器，降低发票后尚未 schedule 的
  漏等窗口。

### 4.5 输出

- 回合提交即交付：先完成先输出，不等兄弟回合、不打包批次。
- 模型声明的 effect 由 Turn 盖 `origin_turn_id`；`source==target` 的自目标效果
  在投递入口拒绝；路由丢弃或 handler 不受理时不计入 `TurnResult.effects`，
  attempted/dropped 计数保留审计信息。
- Turn 内 effects 以 `wait=False` 发送：只取受理回执，不等待目标 Turn，避免自锁
  和跨回合同步阻塞。
- `OutputSink.dispatch(role_id, response, turn_id)` 逻辑交付一个 Turn；失败发补偿事实。
  网关交给 sink 的是独立响应副本，返回的执行动作也会复制为结果快照，外部适配器
  不能通过嵌套动作反向改写 `TurnResult`。
- 文本与动作属于同一 Turn 的逻辑输出。提交前台词流式是外部呈现优化：输出端口可选
  实现 `stream_say(role_id, fragment, turn_id)`，收到的是增量片段；完整 `Say` 仍是
  唯一执行事实。最终 dispatch 用 `TurnOutput.say_already_streamed` 去重（完整 say 与已流文本
  相同才跳过），并把 Say 计入 `executed`、`ActionExecuted`、传播与历史。不承诺跨回合物理串行。
- 流式阀门的边界动作闸门只在首段执行一次：流一旦开始无法撤回；未流出时仍走完整 Say
  的正常闸门与执行路径。动作与效果从不流式执行，仍按完整结果交付。
- `ActionDispatcher` 中途失败抛 `ActionDispatchError`，携带已执行前缀与失败动作；
  `OutputDispatchFailed` 与 `CompensationNeeded` 保留这些事实，不能把已执行动作清空。
- 空输出（`say` 为空且无动作）跳过交付，但仍发 `TurnCompleted`。
- `TurnCompleted` 由 Turn 在输出交付与 `total_ms` 计算后发布，载荷为深拷贝结果；
  OutputGateway 只负责 OutputQueued / OutputDispatched / OutputSkipped / 失败补偿事实。
- 交付即最终结果，之后只能补偿；输出完成并发送 TurnSettled 后，准入账本才放行
  下一张票。

### 4.6 单角色与多角色职责总览

| 范围 | 拥有的功能 | 主要文件 |
|---|---|---|
| SingleRuntime 单角色机制 | 入站适配、Effect 唯一投递、角色开关、准入账本、调度、Turn 生命周期、原子提交、输出补偿、只读查询 | `conversation/runtime/runtime.py`、`role_runtime.py`、`turn.py`、`output.py`、`views.py` |
| Scheduler 与调度策略 | FIFO + N 槽、ORDER/READY 组合、优先级/aging、因果依赖、环检测、全局单飞 | `conversation/scheduler/`（scheduler/rules + causal/priority/serial） |
| Role 与 Agent | 角色卡/历史/原子补丁、上下文、provider、工具循环、ResponseParser、ResultRouter | `conversation/role/`、`conversation/types.py` |
| MeetingRuntime 多角色会话 | session 身份与成员预约、私有完全图、floor/eligibility/termination、结构化 Act、audience/visibility、取消/超时、成员加入退出、快照与会议事件 | `conversation/extension/meeting/` |
| 对话层不拥有 | 世界真相、UI、存档格式、剧情分支、自然语言理解策略、共同认知算法、持久化/回放、私有任务真正并行 | 外层 adapter / host / 插件 / 未来经批准的核心演进 |

单角色与多角色共享同一套 Effect、RoleRuntime、Scheduler、Turn 与输出机制；MeetingRuntime
只增加会话编排，不修改单票单回合不变量。会话相关稳定合同留在 meeting 包内，核心
`conversation/types.py` 不理解 meeting_id、floor 或 transcript。

## 5. Role 域

```text
RoleManager（唯一跨层门面） 目录 / 生命周期 / apply / run_turn
RoleStore（角色仓储）       role_opened/role_snapshot/msg_append 编码与重放
Role（单角色聚合）     card / history / 开放 configs
                       + context / provider / records / hooks / tools
RoleAgent（回合引擎）   agent/role_agent.py：context → provider → parse → tools
AgentLoop（工具循环）   agent/agent_loop.py：请求 → 解析 → 工具回填 → 降级
StreamingCompletion（可选）   agent/streaming.py：provider 增量 → say 投影 → 完整响应
叶子                    context / provider / store / hooks
```

- `RoleManager` 是 runtime 看到的唯一角色域接口：`open` 返回 `RoleView`，不提供
  `get() -> Role`；加载由 `RoleStore.load` 完成，外部修改统一走 `apply(RolePatch)`，
  都只转发一次到具体 `Role`。`rebuild_history` 通过 RoleStore 重放记录流。
  `hooks` 是全角色共享的单一钩子总线，可通过 `RoleManager(hooks=...)` 注入自定义
  实现；角色级差异由钩子读取 `RoleHookContext.role_id` 判断，插件通过
  `RoleHookAPI` 统一注册。`records()` 统一读取角色记录流。批量角色操作与修改审计
  可以在管理器增加，单角色原子性与高水位等不变式仍归 `Role`。

- `StoreProtocol` 是无语义的**共享记录流**：`append/append_many/read` 只保证
  `seq/kind/data` 顺序保存与读取，不解释种类、内容、角色或会话语义。默认实现为
  `MemoryRecordStore` 与原子 JSONL `JsonRecordStore`；所有记录立即提交，关闭角色
  不 flush。它是横切持久化设施而非 role 专属功能：因 role 是最内层消费者而 hosted
  在 role 合同，conversation/pipeline 等上层可直接 import（上层→下层）。组合根
  （pipeline）创建唯一实例并注入 role/runtime/meeting，全局 seq 使一条流即可全量回放。
- **存储模型：写窄口追加，读分层投影**。各域拥有自己的编码门面，只写自己的 kinds：
  `RoleStore`（role_*）、runtime（turn_*/effect_*/input_*/output_*）、`MeetingRecorder`
  （meeting_*）。写是追加、立即提交、不跨域写；读不对称——组合根/审计读全量做存档回放，
  域门面按 identity+kind 投影（`RoleStore.records(role_id)`、`MeetingRecorder.rebuild(meeting_id)`），
  角色只见自己的历史投影，永不接触原始流；插件经 `PluginRecords` 窄口（append+read，无管理操作）。
  `RoleStore` 在共享流上拥有角色记录的编码、首次打开、重放与历史重建，返回 `RoleState`，不持有活 `Role`。
- 角色记录固定形状：`role_opened/role_snapshot` 保存 card 与开放 configs，
  `msg_append` 保存历史追加，`role_update` 仅用于审计；重放不执行更新 handler。
  history 的 `seq` 直接取对应 `msg_append` 的全局记录序号，允许空洞。
  `msg_modify/msg_delete` 只用于旧记录重放；运行期临时历史编辑不写 Store。
  重建按记录流重放，未记录的临时修改自然丢失。
- `Turn` 在 BUILD 通过 `RoleManager.view(role_id).last_seq` 记录 `knowledge_upto`；它等于已见
  历史条目的最大 store seq，且包含已删除条目，不会因投影裁剪回退。dialogue 的 seq
  在这之后，因此“本回合实际看到哪一步”可审计。`turn_count` 只数 dialogue。
- 当前触发观察由 `AdmissionTicket.observation_seq` 标识；BUILD 时构建器用只读包装
  在 history_snapshot 中排除它，尾部 trigger 只呈现一次。
- Runtime/Agent 在权威点追加 `input_received/input_dropped/turn_*/model_*/tool_*/
  effect_*/action_result/output_*/runtime_error` 等真正发生的行为记录；EventStream
  只负责实时通知，不自动落盘。Store 只保存后续需要的行为事实；诊断性日志保留在
  运行时/插件边界，不作为持久审计数据。
- 上下文来源定义与管理在 `context/sources.py`，消息格式化在 `context/render.py`：
  系统指令 / 世界观 / 角色卡 / 秘密 / 静态目标 / 历史 / 游戏视图；来源类只提取
  数据并委托渲染函数。`context/builder.py` 只负责组装，trigger 包装在
  `context/trigger.py`，显式压缩在 `context/compaction/`。
- `GameView(role_id, data)` 定义在 `conversation/types.py`，是游戏为单个角色构造的
  当前已知快照；runtime 把 `data` 投影到 `trigger["game_view"]`，contributor 只读
  trigger，不再通过单独参数接收 GameView。游戏负责可见性过滤，核心不解释 data。
- `provider/`：`openai.py`（OpenAI 形式调用，含流式增量与工具参数拼接）、
  `retry.py`（错误分类与退避；流式开始后不重试）、`model_routing.py`（按模型名切换
  provider，内层无流时退化为完整块）。测试用 MockProvider 位于
  `tests/support/mock_provider.py`，不属于框架。完整 provider 必须返回 LLMResponse，
  非法返回按模型调用失败降级；请求/响应同时写入记录，流式增量只投影不落记录。
- `Role.apply_patch(patch)` 是单角色唯一提交实现：校验字段级 RoleUpdate 与
  已知配置键，暂存 card/configs/history，由 RoleStore 统一生成 role_update、
  msg_append，并在 card/configs 变化时追加 role_snapshot；失败回滚全部状态。
  configs 按键合并，未知键原样保存，
  只有已知的 context/tool 配置参与策略校验。`Role` 直接持有 card/history/configs；
  插件私有信息进入 configs 或 `RoleCard.data`。
- `RoleCard` 只保存声明式内容；configs 是 Role 的开放配置袋，ContextPolicy/
  ToolPolicy 只从其中的已知键派生。`Role` 把 context/provider/records/hooks/events/
  tools/parser/router 交给内部 `RoleAgent`，自身保留 records、role_store、tool_gateway
  与 response_parser 等提交和 schema 引用；`Role.response_schema` 只组装 Role
  自己的输出协议。动作、效果与游戏视图由 conversation 作为开放 trigger 文本传入，
  Role 不解析动作/效果注册表，也不接收 `GameView`。
- tools 是只读能力；ToolRegistry 执行前按注册 schema 校验参数，agent 是唯一
  执行消费者，工具注册表、消息回填与输出限额统一在 `role/agent/tools.py`。
  工具调用与结果写入 `tool_call/tool_result` 记录；改变游戏状态使用 actions。
- 框架不内置 MemoryStore 或记忆检索。灰港场景使用的记忆实现放在
  `tests/support/memory/`，是测试专用 `ContextContributor`；正式游戏的能力
  应通过 `Pipeline.register_context_source` 或 role hooks 显式注入。

## 6. 插件层

### 6.1 三层入口

| 入口 | 位置 | 能改什么 |
|---|---|---|
| 接口层 API | `interfaces/api.py` | 入站 middleware/gate、出站动作闸门、只读事件订阅 |
| 表层 PluginAPI | `conversation/plugins/api.py` | 全局/角色级激活策略、调度 ORDER+READY、提交前、路由、effect、工具/动作注册与只读视图 |
| 角色钩子 API | `conversation/role/hooks/api.py` | 六个固定相位：带 RoleHookContext 的上下文/LLM 请求参数/parse/tool/tool-loop 钩子；长期 contributor 由 Pipeline 装配，parser/router 由装配期注入 |

组/区域索引进 `inbound/groups.py`，不是插件；接口实现只 import 合同模块。

### 6.2 接缝（S1, S3–S11）

> 接缝必须先于核心默认动作触发，插件才能拦截。

| 接缝 | 注册 API | 触发时机 | 默认 |
|---|---|---|---|
| S1 激活策略 | `register_activation_policy` / `set_role_activation_strategy` | AUTO 激活前（FORCE 跳过）；先全局硬闸门，再角色级策略 | 未覆盖角色使用默认策略；replace 决定忙时暂缓/顶替 |
| S3 调度排序 | `register_scheduler_order` | 派发前 ORDER | FIFO |
| S3 调度就绪 | `register_scheduler_readiness` | 派发前 READY | 全部就绪 |
| S4 effect handler | `register_effect` | receive_effect | 核心 2 kind（perceive/cancel） |
| S5 路由中间件 | `register_route_middleware` | 投递前 | 原样 |
| S6 提交事实订阅 | `on_event(HistoryCommitted)` | 提交后 | — |
| S7 hooks | `RoleHookAPI` | 压缩后的上下文/LLM 请求参数/ResponseParser 后的响应/tool/tool-loop | 六个固定回调 |
| S8 能力注册 | `register_tool` / `register_action` | 装配 | 空 |
| S9 边变化订阅 | `on_event(EdgeChanged)` + `deliver_effect(cancel)` | 改边后 | 无 |

| S11 提交前策略 | `register_precommit_policy` | 模型生成后、写历史前 | 原样放行 |

另外：`PluginAPI.deliver_effect(effect)` 是插件做节点间影响的统一入口；自目标
效果会被拒绝。事件回调里派生后台工作用 `deliver_effect_later` / `spawn`，任务由
PluginHost 跟踪并纳入 `wait_idle`。工作元数据 `Effect.meta` /
`AdmissionTicket.meta` 是不透明袋（priority/depth/依赖/受众）。`register_effect(..., declarable=True)` 才会进入
LLM 输出 schema 与解析白名单；默认 False，核心与内部插件 kind 不可被模型声明。
可声明 effect 可附 `EffectCodec`，动作必须附 `ActionCodec`，工具可附参数 schema；
这些注册项拥有自己的字段形状，核心不再假设字符串字段。

### 6.3 默认组件

默认实现按功能归属放置，不集中在 `plugins/defaults`；只有其它人新增的实现才通过
`setup(api)` 注册。当前默认件：

| 组件 | 位置 | 关注点 |
|---|---|---|
| `default_actions` | `conversation/actions.py` | 默认动作类型 Emote/MoveTo |
| `card_updates` | `conversation/effects.py` | `update_card` 效果 → 角色域白名单更新 |
| `effect_guard` | `conversation/effects.py` | 模型 effect 的 writes 限制 + 每回合 max_effects |
| `activation` | `conversation/activation/` | 决策主流程、默认环境 / 阈值策略、角色级绑定与安装入口；replace 决定忙时暂缓/顶替 |
| `graph` | `conversation/graph/graph.py` | 唯一门面：拓扑、方向策略、逐边投递、可选 routing/propagation；由 Runtime 持有并安装 |
| `propagation` | `conversation/graph/propagation.py` | 生成 speech effects，并负责单条/批量分发与传播收尾（Graph 内部件） |
| `routing` | `conversation/graph/routing.py` | 通道 can_activate/visible、定向受众、私聊匿名化、改边取消（Graph 内部件） |
| `graph_scope` | `conversation/graph/subgraph.py` | 会议全连接图与定向剪边，不改全局拓扑 |
| `causal` | `conversation/scheduler/causal.py` | 因果 meta + CausalGuard 环检测 + READY/持留 |
| `priority` | `conversation/scheduler/priority.py` | 固定优先级与按请求等待时间增长的 aging |
| `serial` | `conversation/scheduler/serial.py` | SerialRule 全局单飞 |

`conversation/plugins/` 只保留基础设施（host/api/precommit），不再存放当前项目的默认实例；
工具注册与执行逻辑统一在 `conversation/role/agent/tools.py`，插件只读投影在
`conversation/runtime/views.py`。
默认效果实现集中在 `conversation/effects.py`，其余默认件
按 runtime/graph/scheduler/actions 归位。组/区域索引在 `inbound/groups.py`；角色功能按归属
进入 `role/context/` 等能力包；`hooks/` 只保留通用注册与相位总线。
工具输出限额与工具消息回填属于 `conversation/role/agent/tools.py`。

组织原则：**正交相位 + 频率预设**；包含靠组合（activation 覆盖接收裁决，
causal-propagation = propagation + causal，serial 与 causal/priority 正交），不写单体大插件。
激活决策只给 activate/replace 与原因，不保存触发；忙时暂缓产生的 pending 归
RoleRuntime，并在 Turn settle 时按知识水位结算。
`routing` 只修改/过滤沿边信息；`propagation` 只查边传递；`edges` 只增删边。
权限解析对非法布尔、写权限与配额 fail-closed；改边取消同样使用空来源内部 effect。
拓扑出边会过滤自环/未知成员并去重。传播在投递任务全部落地后才清理定向受众，
取消或关闭也会释放标记；非法/负深度停止传播。effect_guard 只约束带
origin_turn_id 的模型效果，可信游戏/插件 effect 默认 bypass。
GraphScope 只保存会议成员与剪边，不解释发言顺序。
边界示例：调度先后由 causal/priority 的基础规则或 ORDER/READY 插件负责；多角色会议
这种自定义入站事件 + 共享记录 + 业务发言顺序的流程由 `extension/meeting/` 负责。

### 6.4 预设档位

`install_preset(preset=...)`：

- **minimal**：仅核心机制。
- **standard（默认）**：actions + card_updates + activation + propagation + audience。
- **causal**：standard + causal（因果依赖/就绪排序）。
- **full**：causal + edge_permissions + effect_guard。

causal 与 priority 分别占用 READY 与 ORDER，可同时启用；propagation、audience、
edge_permissions 由 Runtime 的 `install_graph` 统一安装，仍可逐项开关。逐项布尔开关可覆盖
预设。权限组件必须显式接收 `channel_permissions`，预设不建图、不从活角色隐式
推权限。游戏用 `ChannelPlan` 记录纯边/权限数据，再通过 `session.update_edge`
逐条建图；运行期改边仍走 `Pipeline.update_edge`。preset 不安装具体 context
来源，`RoleStateContributor` 由默认上下文装配方显式注册；记忆等业务能力由开发者
通过通用 `ContextContributor` 或 role hooks 注入，预设不安装具体记忆来源。

## 7. extension

### 7.1 判据

`conversation/extension/` 与 runtime 同级，放**替换型、需要重构流程**的扩展类；
简单叠加仍用 plugins。判据只有一条：**是否需要替换流程，而不是给现有流程加规则/接缝。**

- 加规则：激活闸门、调度排序、路由过滤、effect handler、工具/动作、
  上下文/记忆钩子 → plugins / role hooks。
- 加会话协议：自定义输入事件、跨回合共享记录、阻塞式协调多个角色 → extension。
- 改执行骨架：换 turn 提交/交付顺序、输出网关、调度器结构、节点外壳 → extension。
- 顺序和因果始终属于调度层：`causal` 的 `meta.depends_on` + READY/持留 + wake，
  或插件注册的 ORDER/READY；不为“内部对话有先后”新开 extension 类。

### 7.2 可覆盖的骨架

| 骨架 | 默认 | 用途 |
|---|---|---|
| `_create_scheduler` | FIFO + N 槽 | 换队列/规则/槽位 |
| `_create_output_gateway` | 即时交付 + 补偿 | 换交付策略 |
| `_create_role_runtime` / `_role_runtime_class` | RoleRuntime | 换准入账本 |
| `RoleRuntime._create_turn` | Turn | 换叫号后的回合执行器 |
| `Turn.execute` / `_run` | 提交/交付主体 | 覆盖单回合执行顺序（稳定入口是 `execute`） |
| `_route_effect` | 路由中间件 | 权限/改写/丢弃 |
| `_decide_activation` | RoleActivation → ActivationBindings | 替换激活入口与忙时顶替 |
| `_trigger_for` | RoleRuntime 内联默认 | 自定义触发载荷 |
| `_apply_effect` | 注册表分发 | 自定义 effect 语义 |
| `_after_commit` | 空 | 提交后编排（扩展钩子异常会被隔离） |

装配时由游戏/Pipeline 直接选择类：`Pipeline(..., runtime_cls=MeetingRuntime)`，
没有中央注册表，新增扩展只增文件。extension 只能 import 合同模块、runtime/scheduler
基类与 role 只读类型；runtime/plugins 永不 import extension（架构测试守护）。
不新增共享字段；扩展状态用 role_id/turn_id/(source,target) 侧表，或
`meta` / `data` / `configs` 开放袋。所有写入仍走 base 命令与 effect。

### 7.3 meeting 的定位

`conversation/extension/meeting/` 是一个完整的多角色会话协议包：

- `meeting_types.py`：MeetingRequest / MeetingLimits / MeetingTurn / MeetingAct /
  MeetingSnapshot / MeetingDecision / MeetingError 与会议事件（纯数据合同，不含策略实现）；
- `meeting_policy.py`：MeetingPolicy 合同与默认策略，以及 eligibility、floor 与策略结果校验；
- `meeting_scope.py`：MeetingScope（单场私有状态/轮次/acts/当前话轮/GraphScope）、
  MeetingSessions（活动索引/角色预约/成员增删）与 SessionBoundary（跨会话隔离/
  私有边/audience/visibility/私有任务静音）；三者职责分离，同文件聚合；
- `meeting_record.py`：Act 投影（build_act/act_payload/action_data）与 MeetingRecorder
  （Act 事件桥、meeting_* 持久化、按 meeting_id 重放），用共享 StoreProtocol；
- `meeting_runtime.py`：MeetingRuntime，负责生命周期、floor 编排、取消、成员/边
  外界接口、终态与快照，并在权威点委托 recorder 落记录。

角色预约索引由 `MeetingSessions` 持有，`MeetingScope` 只保存单场会话状态；两者职责
分离、同放 `meeting_scope.py`，不合并成一个类。
MeetingRuntime 继承 SingleRuntime，但不修改单角色不变量：每个角色同一时刻只属于
一个 session，session 内部串行，不同 session 可并行。角色之间仍只通过 Effect
交流；session 内默认完全连接，外界可调用 `cut_meeting_edge` / `restore_meeting_edge`
修改会话私有边；角色不能改边，也不能直接申请改边，只有外界通过 runtime 接口修改。
外界还可调用 `join_meeting` / `leave_meeting` 调整成员：新成员自动获得双向会话边，
加入时仍校验 `max_members`、角色空闲与预约冲突；当前发言成员不能退出，最后一名成员
退出时会议以 `no_members` 结束。会议进入终态后，成员与边修改返回 `meeting_closed`。

MeetingRuntime 直接把 `CausalPolicy` 的 READY 与 `AgingRule` 的 ORDER 组合成
`Scheduler` 基础规则；因果环检测、优先级 aging 直接生效，不需要再安装调度插件。
单角色运行时不创建这两组策略。Runtime 在 `TurnCompleted` 调用 `Graph.transmit_turn`；
propagation 只从实际执行的 `Say` 生成并分发 speech，提交后输出失败时保持沉默；
带 meeting_id 的回合不参与全局传播。

`wait_idle` 等待会议 owner task；调用方取消、`cancel_meeting`、`close_role` 与
`MeetingRuntime.close` 都会先取消并等待当前 Turn settle，再释放角色预约。
`wait_meeting` / `wait_idle` 只观察 owner，等待者被取消不会取消会议；终态快照与
router 清理由事件发布前原子完成。session 路由在插件 middleware 前后各校验一次，
不可见 Act 使用中性 source，避免 payload 与历史元数据泄漏 speaker。audience/visibility
既约束 runtime 投影的 Act，也约束当前话轮期间角色自发的 Effect；输出 adapter/UI
如何展示仍由外层负责，不属于对话层保证范围。

MeetingAct 同时记录 say 与 actions，action-only 回合不会再被误记为沉默；默认 floor
优先放行被其他角色点名请求的候选。活动快照包含 current speaker、act id、剩余时间、
audience/visibility 与会话边，并发布 `MeetingTurnStarted` 事实。所有对外快照与 Act
事件都使用深拷贝，调用方修改嵌套 actions 不能污染终态记录。

当前不实现“会议 Turn 与私有单角色 Turn 真正并行”；这需要改变 RoleRuntime 的
单票单回合不变量，必须另行批准。

### 7.4 值得单开扩展类的场景

| 场景 | 替换点 | 说明 |
|---|---|---|
| 自定义输入协议/会话生命周期 | 自定义入站事件 + 侧表 + 节点/运行时子类 | 会议、审判、拍卖、谈判 |
| 替换回合执行顺序 | `Turn.execute` / `_run` | 提交、effect 投递、输出交付的先后 |
| 替换输出交付策略 | `OutputGateway` / `_create_output_gateway` | 批量、多角色原子输出；常规逐字台词已由 `stream_say` 覆盖 |
| 替换调度器结构 | `_create_scheduler` | 动态槽位/lane，而不是只换排序规则 |
| 多角色原子提交/群组事务 | `Turn` / `SingleRuntime` | 全成或全败的跨角色提交 |
| 自定义节点状态机 | `RoleRuntime` 子类 / `_create_role_runtime` | 不能表达为侧表 + effect 的节点行为 |

extension 文件按“一个完整替换流程”组织，不按单个类组织；一个完整扩展可以包含
DTO + 节点子类 + 运行时子类。更完整的设计依据和候选说明见 `PLAN.md` 的 extension 章节。

## 8. 目录结构

```text
conversation/            对话核心
  types.py               中性数据/接缝载荷 + EventStream/EventStreamView（含 SlotState；role 不 import）
  effects.py             EffectRegistry + 通用 codec + 默认效果实现
  actions.py             Say + ActionCodec + 动作注册表 + 默认动作
  response_parse.py      DefaultResponseParser + DefaultResultRouter + SayStreamProjector（默认解析/路由/增量投影）
  turn_events.py         观测事件 schema
  runtime/               执行机制包（实现，适配器/插件不可 import）
    runtime.py           SingleRuntime 单角色门面（event = 方法）
    role_runtime.py      准入账本（pending / AdmissionTicket；SlotState 在 types.py）
    turn.py              叫号后的回合执行（TurnState + Turn）
    output.py            OutputGateway（TurnOutput/OutputSink/RuntimeResolution 在 types.py）
    views.py             只读端口 + 角色/运行时投影 + PluginViews
  activation/            角色级绑定 + 聚合链 + 默认环境 / 阈值策略 + 安装入口
                         binding.py / chain.py / ambient.py / threshold.py
                         install.py
  graph/                 graph.py（Graph：唯一门面；成员/边/逐边投递/路由/传播）
                         edges.py（有向边 + 方向策略/transform）/ topology.py（成员与邻接）
                         routing.py（权限/可见性/定向受众，内部）
                         propagation.py（从 Say 生成 speech effects 并单条/批量分发，内部）
                         subgraph.py（GraphScope：会议全连接图与剪边）
  scheduler/             scheduler.py（唯一功能门面：队列 / 槽位 / 规则组合）
                         rules.py（ORDER+READY / FIFO / CompositeRule / 策略安装入口）
                         causal.py / priority.py / serial.py（可选多角色策略）
  role/                  静态角色域
    role.py             单角色主对象（card / history / 开放 configs、依赖与统一事务，不直接暴露给 runtime）
    manager.py          角色域唯一门面（目录 / 生命周期 / apply / run_turn）
    protocols.py        接口总入口（能力协议、内部端口与六个 hook 回调）
    services.py         Role 写侧实现（字段事务 / 快照 / 历史投影）
    types.py             共享数据合同 + RoleCard/RolePatch/RoleState 命令辅助
    agent/               role_agent.py / agent_loop.py / streaming.py / tools.py
    context/             builder.py / sources.py / render.py / trigger.py
                         compaction/（compact / strategy / validation）
    provider/            openai.py / retry.py / model_routing.py
    store/               record_store.py（MemoryRecordStore / JsonRecordStore）
                         role_store.py（角色记录编码 / 重放 / 历史重建）
                         json_file.py（JSON 文件读写）
    hooks/               api.py / role_hooks.py / hook_bus.py
  plugins/
    host.py / api.py / precommit.py
    仅插件基础设施；默认实例已归位到 runtime/graph/scheduler/actions/根层
  extension/             复杂扩展类（与 runtime 同级）
    meeting/             多角色会话协议包
      __init__.py        公共导出
      meeting_types.py   请求 / act / 快照 / 事件（纯数据合同）
      meeting_policy.py  MeetingPolicy 合同 + 默认策略 + eligibility / floor 校验
      meeting_scope.py   MeetingScope + MeetingSessions + SessionBoundary（状态/索引/边界）
      meeting_record.py  Act 投影 + MeetingRecorder（事件桥 + meeting_* 持久化 + 回放）
      meeting_runtime.py MeetingRuntime 编排

interfaces/              boundary.py / api.py / types.py
inbound/                 input_port.py / adapters.py / groups.py
outbound/                dispatcher.py / output_port.py
pipeline/                core.py / assembly.py / adapter.py / session.py / loader.py / presets.py / channels.py

studio/                  独立项目工作台
  project.py             声明式项目合同与原子保存
  assembly.py            会话装配：适配器 / provider / 通道 / 角色开放
  records.py             Studio 记录域：提交摘要、揭示与事件窗口
  ledger.py              事实台账：初始知识 + 已记录揭示的唯一投影
  engine.py              StudioRuntime：生命周期、提交编排、编辑命令与快照
  game.py                无引擎适配器：世界状态与输出实时缓存
  server.py              本地 HTTP API 与静态资源服务
  providers.py           mock / scripted / OpenAI 环境变量装配
  context.py             纯说话指令与事实台账 contributor
  templates.py           game / narrative 内置模板
  profiles.py            策略模板：speech / reactive / causal / full 预设映射
  cli.py                 init / check / run / serve
  web/                   index.html / app.js / styles.css
  tests/                 项目、记录、运行时与 HTTP 服务回归

tests/                   233 tests + 11 scenarios
  functional/            7 个核心归属文件：architecture / contracts / runtime / role /
                         agent / plugins / pipeline；meeting 扩展机制独立在 test_meeting.py
  scenarios/             场景脚本 + 验收断言（run_all / village / director /
                         causal_propagation / memory / meeting / meeting_lab /
                         proactive / greyhaven / greyhaven_beacon_testimony /
                         greyhaven_chain / greyhaven_save）
  examples/              demo.py / plugins/ / saves/（运行产物）
  support/               夹具与游戏侧替身：assets / game_adapters / text_game / harness /
                         roles / memory / mock_provider（测试专用示例，不属于框架）
  content/               世界与角色卡 JSON：village / greyhaven
```

框架包直接位于仓库根（没有 `npc_agent/` 外层），import 形如
`from conversation.runtime import SingleRuntime`；测试与样例一律走
`tests.*`（如 `python -m tests.examples.demo`）。

### 8.1 Studio 工作台

Studio 是框架外的独立项目工作台，不修改对话核心。`StudioProject` 负责声明式角色、
通道、事实、场景与脚本；`profiles.py` 把 speech / reactive / causal / full 常用组合
映射为预设覆盖；`build_assembly` 把项目、策略模板与记录流装配成 GameSession；
`StudioRuntime` 负责生命周期、提交编排、编辑命令与观测快照。事实知识由 `FactLedger`
维护：初始持有来自项目，运行期揭示写 `studio_reveal` 记录并在重启时重放，实时与
重建结果必然一致。输出动作只从 `action_result` 记录重建，适配器内存列表仅是实时缓存。
所有写操作共用一把 mutation 锁，策略切换等待在途提交；角色编辑即时写入活角色而不
重建会话。项目编辑保持显式保存，`project_dirty` 暴露未保存状态。

本地 HTTP 服务默认绑定 `127.0.0.1`，线程只做 IO，协程统一回到一个事件循环；
请求体限制 1 MiB，静态资源使用白名单路径，`message_role` / `source_id` 在服务边界
校验。网页工作台无外部前端依赖，支持提交、场景/脚本回放、角色与场景编辑、事件追踪、
项目显式保存和状态导出；输出、提交与事件只返回最近窗口并单独上报总数。动态内容必须用
`textContent` 渲染，不能把项目文本直接插入 `innerHTML`。该服务没有鉴权，不应直接
暴露到公网。真实模型仍只读取 `NPC_LLM_*` 环境变量。

## 9. 常见扩展路径

| 想加什么 | 改哪里 |
|---|---|
| 新游戏接入 | 实现 `GameAdapter` + 可选 `AdapterLifecycle`，用 `build_game_session` 装配并通过 `GameSession` 提交 `EngineEvent` |
| 新游戏输入适配 | `inbound/` 新增适配器 → `Effect(kind="perceive")`；内容/新增变量放 data，工作参数放 meta；不动 conversation |
| 新游戏输出适配 | 实现 `GameOutputPort.execute` 并返回 `ActionResult`；需要逐字显示台词时再实现可选 `stream_say`（收到的是增量片段）。动作闸门由 outbound dispatcher 统一处理 |
| 温和接收 / 忙时顶替 | 注册全局 S1 激活策略，或用 `set_role_activation_strategy` 绑定单个角色；`ActivationDecision.replace` 表达忙时顶替；需要评分时使用 `conversation/activation/threshold.py` |
| 主动发起 | 提交带目标文本的 perceive Effect，由场景策略或 FORCE 决定是否开工 |
| 简单节点间交流 | 启用传播组件，或订阅 HistoryCommitted + `deliver_effect_later` |
| 多角色会议/议程/共享记录 | `conversation/extension/meeting/` 这类替换型扩展 |
| 会议私有子图/剪边 | `conversation/graph/subgraph.py` 的 `GraphScope`；全局拓扑仍走 runtime |
| 因果/先后/全局单飞 | `conversation/scheduler/causal.py` / `serial.py`；插件式注册 SchedulerReadiness + wake |
| 优先级/aging | `conversation/scheduler/priority.py`；插件式注册 SchedulerOrder |
| 定向发言/私聊 | `Pipeline.direct_speech` / `runtime.direct_speech`；visible=False 渲染为“有人” |
| 通道权限 | `ChannelPlan` + `Pipeline.update_edge` / `set_channel_permission`；模型写权限/配额再加 `conversation/effects.py` |
| 更新角色卡 | 投递 `update_card` effect（默认组件 `conversation/effects.py`） |
| 临时上下文块 | `ContextProtocol.add_block(build, block)`；只作用于本次构建 |
| 长期上下文来源 | 开发者在 `Context` 内部实现 `ContextContributor`，通过 `Pipeline` / `GameSession.register_context_source` 装配 |
| 新模型/存储 | 实现 `ProviderProtocol` / `StoreProtocol`，由 Pipeline 注入；需要逐字台词时再实现可选 `StreamingProviderProtocol.stream` |
| 自定义模型输出格式 | 实现 `ResponseParser`，通过 `Pipeline` / `build_game_session(response_parser=...)` 装配 |
| 自定义模型结果处置 | 实现 `ResultRouter`，通过 `Pipeline` / `build_game_session(result_router=...)` 装配，返回 `TurnProduct` |
| 自定义工具执行 | 实现 `ToolGateway`（执行 + schema 同源），通过 `Pipeline` / `build_game_session(tool_gateway=...)` 装配 |
| 新角色状态更新 | 提交字段级 `RoleUpdate(field, value)`；字段白名单由 Role 校验 |
| 新节点效果 kind | `register_effect(kind, handler, declarable=..., codec=...)`；语义与字段形状由插件解释 |
| 新调度策略 | 分别注册 scheduler ORDER 或 READY；两者可组合 |
| 提交前校验/改写 | `register_precommit_policy` 处理 `PreparedTurn` |
| 输入信号变换/过滤 | `InterfaceAPI.on_inbound_middleware` + `on_event_received` |
| 新记忆/检索/摘要 | 自定义 `ContextContributor` / role hooks；测试用示例见 `tests/support/memory/`，框架不内置 |
| 复杂替换/重构流程 | `conversation/extension/` 新增子类，装配时 `Pipeline(runtime_cls=...)` |

## 10. 运行与验证

functional 核心按 `architecture / contracts / runtime / role / agent / plugins / pipeline`
七个归属文件组织，meeting 扩展机制单独放在 `test_meeting.py`；新增测试进入对应文件，
不按插件、版本或单个方法新建模块。
共享替身放进 `tests/support/`；重复案例用 `subTest` 或参数表，竞态、回滚、补偿和
关闭围栏等唯一回归保留独立方法。scenarios 继续承载完整业务路径，不拆成机制断言。

```bash
python -m tests                                        # 全部 233（functional + scenarios）
python -m unittest discover -s tests -t .              # 同上
python -m unittest discover -s tests/functional -t .   # 仅机制/功能测试
python -m unittest discover -s tests/scenarios -t .    # 仅场景验收
python -m unittest discover -s studio/tests -t .       # Studio 31 项
python -m tests.scenarios.run_all                      # 11/11
python -m tests.examples.demo
python -m tests.examples.demo --plugin tests/examples/plugins/example_hooks.py
python -m tests.examples.demo --plugin tests/examples/plugins/role_guard.py
python -m tests.examples.demo --plugin tests/examples/plugins/group_router_plugin.py
python -m tests.examples.demo --plugin tests/examples/plugins/priority_scheduler.py
python -m tests.examples.demo --provider openai
```

真实模型使用环境变量 `NPC_LLM_BASE_URL` / `NPC_LLM_API_KEY` / `NPC_LLM_MODEL`。
改动后至少跑单测 + 场景；改 import 关系必须跑
`tests/functional/test_architecture.py`。旧独立 RoleStore JSON 信封不再进入记录读取路径；
demo 冒烟请使用新的 `--saves` 目录，避免旧运行产物干扰。

### 10.1 十一个场景

| 场景 | 覆盖 |
|---|---|
| `village` | 村庄广播 / 传播 / 并行 |
| `director` | A/B 多轮对话（因果传播驱动） |
| `causal_propagation` | 扇入 / 时间轴 / 死锁 / 配额 / 改图对账 |
| `memory` | 历史窗口 / contributor 注入知识 |
| `meeting` | 多角色会议 / 结构化 act / 私有可见性 / 因果顺序 |
| `meeting_lab` | 双会并行 / 外界剪边 / 私有投影 / 跨会话隔离 |
| `proactive` | 角色卡目标 / 人格自检闸门 |
| `greyhaven` | 第 1 幕：测试用记忆示例 / 秘密门控 / 离屏信息 |
| `greyhaven_beacon_testimony` | 短故事：会议 / 私有证词 / 外界剪边 / 黎明公议 |
| `greyhaven_chain` | 9 角色五幕游戏导演（主路径 + 关键分支） |
| `greyhaven_save` | 组合存档（游戏状态 + 历史 + 测试用 MemoryStore） |

### 10.2 灰港五幕验收

- 主路径结果：镇子得救、守夜灯重亮、镇长认罪、塞拉斯被制服、无死亡。
- 关键分支：不救莉亚 → 格伦战死且灯不亮；弱证据 → 玩家失去公信力；
  与塞拉斯交易 → 镇子不得救；承诺破裂 → 艾琳信任下降。
- `greyhaven_chain` 的真相/位置/关系/秘密/证据/分支/离屏事件/动作输出都在游戏侧。

## 11. 已知边界与路线

### 11.1 核心不做

- 节点间传播、因果顺序、全局单飞、优先级、定向发言：由 graph/scheduler 的默认组件
  或插件组合实现。单角色单票单回合与唯一 pending 是核心 invariant。
- 角色给自己发 effect：核心直接拒绝；自更新走 `RoleManager` 门面。
- 记忆/信念/关系/心情/检索/摘要/规划：role hooks 与游戏侧。
- 动作/效果/角色更新的流式执行：只有 say 支持提交前增量呈现；动作与效果仍等完整
  解析和提交，不保证跨回合物理串行。
- 插件热重载/依赖管理/沙箱、多场景管理、拓扑与记忆之外的通用持久化：
  按真实需求排期。

### 11.2 诚实边界

- 已交付输出不可撤回；核心只发 `output_failed` / `close_postcommit` 补偿事实。
  tools 只读，游戏状态变更走 actions。流式台词在提交前已经到达游戏，因此完整
  结果不匹配时无法撤回；`TurnOutput.say_already_streamed` 只在完整 say 与已流文本一致时去重。
  流式开始后 provider 不重试；工具启用时不流式。precommit 策略看到的是完整结果，
  无法阻止已经流出的前缀。
- `wait_idle` 等待“无运行中 Turn 且无可派发取餐票”；被就绪规则持留的票不算忙，
  也不等待不请求激活的 Effect handler。
- 因果依赖中止后，既有依赖工作保持持留，新依赖以 `dependency_aborted` 拒绝；宿主需
  显式取消被阻塞角色。`CausalPolicy` 的已提交 turn_id 集合仍随运行时长增长，
  长驻进程应由使用方增加保留策略。
- 卡更新作用于活角色且 id 不可变；card 与 history 都是 StoreProtocol 记录的投影。
  Turn 活跃期间外部 card/config 更新延迟到 settle，observation 仍立即记录；
  history 当前只追加，旧 `msg_modify/msg_delete` 仅用于记录重放，重开或
  `rebuild_history` 后回到记录流事实。
- 压缩只作用于本轮 prompt 的 APPEND_ONLY 历史视图；不修改 Role.history 或 Store，
  也不能删除 system、persona、SLOW/VOLATILE 上下文与 trigger。
- 节点间传播默认关闭；标准预设通过 `Graph` 的 propagation 能力沿边交流，且 effect 不能指向自己。
- `close_role` 默认先 drain 活跃 Turn（有超时兜底），再归档；全局 runtime
  close 走强制取消，避免退出无限等待。
- `TurnSettled` 之后槽位才空闲；提交后到达的激活只能成为 pending，不能并发
  开同角色第二回合。
- 普通 pending 是“软触发”：当前 Turn 已看到该观察时会被合并；强制/顶替意图
  必须显式标为 required。
- 会议 audience/visibility 保证覆盖 runtime 投影 Act 与当前话轮角色 Effect；输出
  adapter/UI 的展示与审计由外层负责。会议转录的记录与回放由 `MeetingRecorder` 在
  共享记录流上承担；世界存档格式、共同认知算法和自然 floor 不属于对话层。

### 11.3 后续方向

尚未排期：真实模型小样本验证、真实引擎接入、原地 reload steer、通用持久化与
插件管理、会议 Turn 与私有单角色任务真正并行（需单角色核心演进，另行批准）。
role / conversation / 外层（interfaces / inbound / outbound / pipeline）已收尾；
studio 已完成结构重构与正确性收口（v0.85.0）。编辑能力补全（事实/通道/角色增删、
脚本编辑、状态导入）与实时事件推送是后续独立任务。

当前实现要点（细节见对应章节）：外部输入统一为 Effect，节点只通过
`receive_effect` 受理；Role 把运行依赖交给内部 RoleAgent，写事务/快照/历史投影
实现在 `services.py`，角色记录编码/重放/原子提交在 `store/role_store.py`；
actions/effects/gameview 的默认解析与格式化在 conversation，Role 只接收 trigger
文本；流式 say 按“外部增量呈现 + 内部原子提交”落地，动作/效果仍不流式；框架不内置
memory，灰港场景使用 `tests/support/memory/` 的测试示例。

完整版本演进（v0.43 至今）见 `PLAN.md` 附录 A；设计依据、触发条件与候选
extension 场景见 `PLAN.md`。

## 12. 给下一次会话的接手清单

### 阅读顺序

1. 本文件（现状、规则、边界）。
2. `conversation/role/types.py`（共享数据合同 + RoleCard/RolePatch 命令辅助）+ `conversation/role/protocols.py`（能力接口、内部端口与六个 hook）+ `conversation/role/services.py`（Role 写侧实现）+ `conversation/role/context/compaction/compact.py`（压缩定义与主流程）+ `conversation/role/store/record_store.py` + `conversation/types.py`（含 EventStream 与 GameView）+ `effects.py` + `role/agent/tools.py`。
3. `PLAN.md`（设计依据、extension 判断、路线）。
4. `conversation/role/manager.py`（唯一门面与 role_factory）、`conversation/role/role.py`（状态、写入口与回合执行委托）、`conversation/role/services.py`（写事务与历史投影）、`conversation/role/types.py`（RoleUpdate/RolePatch 校验与命令构造）。
5. `conversation/runtime/runtime.py`（SingleRuntime 单角色门面）与 `runtime/views.py`（插件只读投影）。
6. `conversation/runtime/role_runtime.py`（准入账本：pending / ticket / settle）。
7. `conversation/runtime/turn.py`（叫号后的执行、提交、交付与 settle）。
8. `conversation/activation/`、`conversation/graph/graph.py`（Graph 门面）与 graph 内部件、`conversation/graph/subgraph.py`、`conversation/scheduler/causal.py` / `priority.py`（默认件与多角色能力落位）。
9. `conversation/extension/meeting/`（多角色会话协议与 MeetingRuntime）。
10. `tests/scenarios/greyhaven_chain.py`（五幕游戏导演）。

### 动手前检查

- 先跑 `python -m tests` 与 `python -m tests.scenarios.run_all` 确认基线。
- 任何 import 关系调整后跑 `tests/functional/test_architecture.py`。
- 依赖只允许上层 → 下层：role 不 import conversation 其他模块；conversation 不
  import interfaces/inbound/outbound/pipeline；适配器不 import pipeline。共用类型
  定义在下层（role 与 conversation 共用归 role，conversation 与适配器共用归
  conversation），由上层反向引用。
- 适配器只 import 合同模块（conversation / role 的 types、actions、turn_events、
  hook_bus 等），不 import 实现模块；合同模块只依赖自己所在层及更下层
  （纯类型导入用 TYPE_CHECKING）。
- `test_role_does_not_import_conversation` 守护 role 最内层；共享类型只能放在
  `role/types.py` 或更低层，不得新增 role → conversation 依赖。role 对上层能力
  （registry / event sink / hook bus）只通过 `role/protocols.py` 或 hooks/api.py
  的窄协议使用。
- 可替换能力的专属合同（压缩报告、来源选项等）留在能力包；只有跨能力固定接口的
  请求/响应形状才进 `role/types.py`，避免共享类型枢纽变成插件细节垃圾场。
- `conversation/plugins/` 只保留 api/host/precommit；工具注册与执行在 `role/agent/tools.py`，
  只读投影在 runtime/views.py；默认实现放在 runtime/graph/scheduler/actions 或根层，
  新增实现才通过 setup(api) 注册。
- runtime 只通过 `RoleManager` 访问角色，不调用 `RoleManager.get()`、不持有活 `Role`；
  单角色修改实现仍由 `Role` 完成，管理器负责目录、生命周期与唯一门面。
- Role 是单角色主对象，只保存 card/history/configs；所有修改都是字段级
  RoleUpdate，由 apply_patch 统一暂存、记录和提交。history 是 records 的投影，
  不是第二份权威存储；当前路径只追加，旧 msg_modify/msg_delete 仅用于记录重放。
  写事务与历史投影实现放在 `services.py`，Role 保留公共薄入口，不把
  RoleCommit/RoleHistoryService 加成第二层门面。RoleStore.load 返回 RoleState，
  RoleStore.save 接收 card/configs 与待提交历史并返回实际序号，不直接修改活 Role；
  加载/重放与提交仍分别归 RoleStore 和 Role 事务。
  覆盖类能力（context+compaction、provider、records、hooks、events、schema、
  tools、parser/router）由装配方直接注入 Role；Role 只依赖合同与内部 RoleAgent，
  不 import context/provider/store 的具体实现。
- 可替换实现只通过窄接口接入：`role/protocols.py` 的 `StoreProtocol`
  （append/append_many/read）、`ContextProtocol`、`ProviderProtocol`、
  `ResponseParser`/`ResultRouter`、`ToolGateway`（执行与 schema 同源）；
  parser/router 由装配期注入，不进入 RoleHookAPI。`RoleAgent`/`AgentLoop` 是固定框架，
  hooks 只做相位插入，不开放整块替换。
- `Role.card` 返回深拷贝，`ContextRolePort` 不暴露 tool_policy；contributor 的
  trigger/game_view 输入为独立副本。`RoleUpdate` 是字段级修改；`Role.apply_patch` 必须拒绝重入，并在 records append
  失败时回滚 card/config/history/高水位。history 临时编辑必须允许从 Store 重建，
  不得写回记录流。
- StoreProtocol 只认识 seq/kind/data；不要在 Store 内引入角色、受众、分支或记录分类。
  history、Studio 与插件都是 records 的投影，按 watermark 惰性重建；测试用
  MemoryStore 也只是测试示例自己的存档，不属于框架核心。
- 上下文层是稳定性契约：STATIC/SLOW 用 system，APPEND_ONLY 用 user/assistant，
  VOLATILE 默认 system，TRIGGER 的消息角色由投递方 `message_role` 决定（user/system）。
  同层来源先按 `ContextPolicy.source_order`，
  再按显式 `order` 排序；未声明 order 的来源默认放该层最后。每轮变化的内容不得
  放到 APPEND_ONLY 前面。
- 压缩只能拿到唯一 APPEND_ONLY 历史块，不能看到或删除 system/persona/trigger；
  历史编辑是投影级操作，重开或 `rebuild_history` 会回到 Store 事实。
- 不把记忆/因果/传播/卡更新等语义塞回核心；走接缝与插件。
- 核心 effect kind 只保留 perceive/cancel；内容分类与激活原因不进入核心。
  原因写入开放 data，呈现方式只由外部提供 `message_role`；不要恢复 intent、
  initiate 门面或 activate kind。
- Role 不推断信息类别：trigger 文本由投递方写好，Role 只按 `message_role`
  渲染 user/system。AUTO 紧急度只读取开放的 `urgent`/`salience` 等策略字段。
- 记住准入与执行的分界：Ticket 在 RoleRuntime，叫号后的 phase/提交/交付/settle
  在 Turn；不要把它们合并成一个自由修改状态的类。
- 发票后入队前的取消窗口必须由 RoleRuntime 取消标记覆盖；换票期间暂停 pending
  放行，旧票落地后再结算新意图，不能只依赖 scheduler.cancel_queued。活跃 Turn
  被 replace 时先自然收尾，不能直接递增 generation 丢掉已完成结果。
- 角色来源的 effect 只能发给其他角色；外部/管理者来源使用空 source。自目标在投递入口拒绝。内部 cancel 使用空
  source + `meta.runtime_internal=True`，不能占用可能与角色重名的 source 字符串。
  Turn 内 effect 只 send，不等待目标回合。
- 激活策略只能返回 `ActivationDecision(activate, replace, reason)`；两个字段都是
  固定布尔，不要恢复三态决策、数值强度或 bool/None 兼容。默认策略绑定所有未覆盖
  角色，角色级策略只覆盖目标角色；`register_activation_policy` 只作为全局硬闸门，
  不能替代默认/角色策略的绑定职责。`Effect.activation` 仍是没有 None 的三态输入，
  默认 NEVER；handler 只返回 `request_work` 布尔。
- pending 只能由 RoleRuntime 持有；激活策略只返回 `ActivationDecision`，不得私藏工作项。
- 插件注册的 effect 默认仅供内部使用；只有显式 `declarable=True` 才进入 LLM
  输出 schema。
- extension 只增文件、不改 runtime/graph/role；可用 graph 的 `GraphScope`，需要新骨架钩子时按框架演进处理。
- causal/priority 的基础规则与插件 ORDER/READY 叠加；插件只注册 READY 或 ORDER 时不得覆盖基础规则。
- graph 默认件按功能分文件：边与方向策略在 edges、边信息修改在 routing、传播生成在 propagation；Graph 负责逐边投递，不要合并成一个自由修改状态的大组件。
- `ResponseParsed` / `TurnCompleted` 发布深拷贝载荷；EventStream 复用 HookBus 的注册
  快照，观察者不能通过修改事件或增删订阅改变当前发行语义。Graph 传播只传播
  实际执行的 Say。
- say 流式只在提交前投影台词；动作、效果与 RolePatch 仍等完整解析/提交。工具启用时
  不流式。`stream_say` 收到的是片段，最终 `TurnOutput.say_already_streamed` 只在完整 say 与
  已流文本一致时去重；动作闸门只检查首段。中断已有台词时，provider/解析失败转为
  部分正常回合，显式中止用 `PartialTurnCommitted` 写最小历史；precommit 拒绝和提交
  失败不补写。
- 边界闸门必须返回 bool，None/0/异常按拒绝处理；`GameSession.events` 只暴露订阅投影。
- 可声明 effect 的 `activation` 只能声明 never/auto，FORCE 保留给外部权威输入。
- 会议 middleware 改写后必须按原可信令牌重新校验 source/target 会话成员并重新盖章；
  取消清理需屏蔽后续取消，Act 嵌套动作使用深拷贝。
- 角色不能修改会话边或成员；只有外界通过 MeetingRuntime 的 cut/restore/join/leave
  接口修改，且终态会议拒绝修改。
- 不引入向后兼容层；直接改到最新设计并同步 tests/docs。
- 真实模型密钥只走环境变量。

**版本演进摘要**见 `PLAN.md` 附录 A。
