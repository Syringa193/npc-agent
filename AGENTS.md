# npc-agent 工程指南（v0.98.0）

> 面向在本仓库工作的 AI agent 与开发者：本文件只放**现在是什么、代码怎么组织、
> 改动必须守什么规则**。
> 项目介绍与接入看 `README.md`；设计依据、演进历史与未来计划看 `PLAN.md`。
> 基线：**0.98.0**（2026-12-11）｜离线测试 **490**｜场景 **12/12**｜Studio **118**。
> 事实优先级：**代码 → 本文件 → `PLAN.md`**。历史决策不会因文档重排而改变。

## 1. 仓库工作规则

### 1.1 三个文档各放什么

| 文档 | 读者 | 放什么 | 不放什么 |
|---|---|---|---|
| `README.md` | 使用者、初次接触的开发者 | 项目定位、能力、快速开始、接入示例、扩展入口、Studio 用法 | 字段级合同、内部相位、崩溃恢复细节 |
| `AGENTS.md` | 在本仓库改代码的 agent/开发者 | 当前架构、依赖边界、类型归属、执行机制、代码规范、测试命令、改动清单 | 版本流水账、已废弃方案的论证、未排期愿望 |
| `PLAN.md` | 做设计决策与规划的人/agent | 为什么这样取舍、删除了什么、验证欠账、借鉴证据、版本演进、路线图 | 可直接从代码读到的字段清单与日常操作步骤 |

更新义务：

- 改结构、合同、依赖方向、测试基线 → 同步本文件。
- 改使用方式、能力清单、示例入口 → 同步 `README.md`。
- 改设计原则、主体会话边界、路线或完成一项 backlog → 同步 `PLAN.md`；
  完成的路线项在 `PLAN.md` 标记为已执行，不把版本流水账搬回本文件。

### 1.2 硬规则

- **真实模型密钥只走环境变量**：`NPC_LLM_BASE_URL` / `NPC_LLM_API_KEY` /
  `NPC_LLM_MODEL`。禁止硬编码、写进角色卡、项目文件或提交历史。
- **不保留向后兼容**：demo 级最新版本，允许直接重命名/删除合同；同步改
  examples、tests、文档，不添加别名、垫片或版本标记。
- **游戏/宿主只依赖 pipeline**：游戏适配器与 Studio 只 import `pipeline` SDK；
  不直接 import `conversation` / `inbound` / `outbound` / `interfaces`。
  插件作者仍可使用 conversation 合同模块；pipeline 永不 import studio。
- **Studio 无鉴权**：HTTP 服务必须保持 `127.0.0.1` 绑定，不得直接暴露公网；
  动态内容必须用 `textContent` 渲染，不能把项目文本插入 `innerHTML`。
- **外部参考仓库只读**：`pi-main`、`AstrBot-master`、`SillyTavern-release`、
  `dsh-tavern-main` 等只用于借用证据，不在其中改代码，也不把它们的字段/枚举
  搬进核心。
- **测试不为行数删覆盖**：可以合并夹具与重复设置，但不得删除唯一回归；
  场景文件承载完整业务路径，不拆成机制断言。
- **改动后至少跑离线套件 + 场景**；改 import 关系必须跑架构护栏。

### 1.3 上手命令

```bash
python -m tests                                        # 全部 490（functional + scenarios）
python -m unittest discover -s tests/functional -t .   # 仅机制/功能测试
python -m unittest discover -s tests/scenarios -t .    # 仅场景验收
python -m unittest discover -s studio/tests -t .       # Studio 118 项
python -m tests.scenarios.run_all                      # 12/12
python -m unittest tests.functional.test_architecture  # 改 import 后必跑
python -m tests.examples.demo                          # 离线 demo
```

## 2. 一页速览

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
3. **单票单回合**：一个节点最多一张在途取餐票 + 一个活跃 Turn；忙时 AUTO 新激活
   进入软 pending，FORCE 进入硬 pending；FORCE+preempt 才能在提交点前中止当前
   Turn；Turn settle 后才放行下一张票。
4. **并行默认**：一条外部输入激活多个节点时，各自独立、并行执行，上限 = 执行槽数 N。
5. **FIFO 调度**：全局一条等待队列 + N 个匿名槽；默认先到先得。
6. **effect 唯一节点操作通道**：外部输入、节点交流与工作请求都以 Effect 表达；
   节点只有一个入口 `receive_effect`，注册表分发。角色自更新走 `RoleManager` 门面；
   角色不能把 effect 指向自己，`source_id == target_id` 直接拒绝。

**关键入口**：

| 入口 | 位置 |
|---|---|
| 游戏/宿主 SDK 面 | `pipeline/api.py`（合同与端口 re-export） |
| 默认实现工厂 | `pipeline/factories.py`（provider / store / context sources） |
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
| 多角色会议运行时 | `conversation/meeting/`（MeetingRuntime） |
| 角色准入账本 | `conversation/runtime/role_runtime.py`（pending / ticket / active Turn） |
| 回合执行 | `conversation/runtime/turn.py`（叫号后的 Turn） |
| 执行机制包 | `conversation/runtime/`（runtime / role_runtime / turn / output / views） |
| 静态角色域 | `conversation/role/` |
| 角色修改命令 | `conversation/role/types.py`（字段级 RoleUpdate / RolePatch；RoleCard 字段常量与 RolePatch 构造辅助都在这里） |
| 角色域门面 | `conversation/role/manager.py`（RoleManager） |
| 类型枢纽 | `conversation/role/types.py`（共享基础）+ `conversation/types.py`（中性数据/接缝） |
| 根模块 | `conversation/` 的 types / actions / turn_events（合同）+ effects（共享机制）；工具注册与执行在 `role/agent/tools.py`，持久记录统一走 `role/protocols.py` 的 StoreProtocol 与 `role/store/record_store.py` |
| 角色历史渲染 | `conversation/role/history.py`（HistoryRenderers / 默认渲染器 / fallback） |
| 导入边界护栏 | `tests/functional/test_architecture.py` |

## 3. 设计原则与归属判断

### 3.1 设计原则（改动前必读）

1. **游戏权威**：角色获取信息的唯一正规途径是外界；传不传、传什么、是否直接对话由游戏决定。
2. **核心简单**：默认不判断语义、不传播、不排序、不记忆；只做机制与数据完整性。
3. **扩展不能更难**：常见功能必须能用插件实现；做不到时先补**通用接缝**（§8），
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

### 3.2 责任阶梯（代码放哪的第一依据）

| 层 | 负责 | 不负责 |
|---|---|---|
| 核心机制 | 单票单回合、激活与工作需求、generation、FIFO+N 槽、effect 注册表、step 提交/交付、观测事实 | 判断谁该说话、传播、排序、记忆 |
| plugins | 给现有流程加规则或接缝：闸门、激活策略、调度规则、路由、effect handler、工具/动作 | 替换整个回合/输出/调度结构 |
| 主体会话运行时 | 与 runtime 齐平的完整会话协议（当前只有 `conversation/meeting/`）：输入协议、会话生命周期、回合顺序编排 | 用规则就能表达的先后/权限/传播 |
| role hooks | 角色内部上下文、LLM 请求、解析、工具钩子的增量逻辑 | 节点调度与拓扑 |
| inbound / outbound | 游戏输入输出适配与边界闸门 | 对话语义 |
| host / adapter | 世界真相、UI、存档格式、账号、导演状态 | 绕过 Effect 直接改节点 |

新需求先分类：核心机制（不变量、合同、固定相位）、插件规则、role hook、
主体会话协议、host 接入。以 SillyTavern 兼容性为例，角色卡/UI/账号/导演状态属于
host；lore、memory、RAG、regex 属于插件；完整的多角色会议协议由
`conversation/meeting/` 承担，未来类似骨架替换需按框架演进批准。

### 3.3 用组件需求矩阵判别“核心是否够用”

“主体最简”不等于代码最少或入口最少，而是**保留组合所需的稳定机制，同时让功能扩展只改自己的文件**。
判别时先列出功能需要的组件，再决定组件属于核心、插件、角色钩子还是主体会话运行时。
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
| 会议、审判、拍卖 | 1–7 + 替换入站/会话生命周期 | `conversation/meeting/`；同类协议先评估 plugins |
| 替换提交/交付顺序或调度器结构 | 重写 2（可能连带 7） | runtime 子类或独立主体会话包，需框架演进 |

编号只表达依赖关系。新增能力时用以下问题检查设计：

1. **核心是否过简**：删除某机制虽能减少代码，但是否迫使每个插件重复保存状态、解析魔法字段或绕过公开接口？
2. **接缝是否归位**：横切规则应注册在插件 API，角色上下文/模型/工具规则注册在 role hooks，
   执行骨架变体才使用运行时子类或独立主体会话包；不能让插件修改 runtime 或其他插件。
3. **数据是否可组合**：跨层载荷使用明确合同；`meta`/`data` 只承载开放语义，不能成为隐藏控制协议。
4. **实现是否只改自身**：理想插件只新增自己的实现与 setup 注册；若必须改核心，先补通用接缝，
   否则重新判断它是否属于主体会话包或需要框架演进。
5. **核心是否过胖**：可替换语义、默认策略和业务编排不进入核心；核心只保留不变量、数据完整性与固定调用相位。

## 4. 总体分层与边界

### 4.1 由外向内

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

### 4.2 几个容易混淆的概念

| 概念 | 是什么 | 流向 |
|---|---|---|
| **event** | 对 runtime 自身的修改，概念上就是门面方法调用，没有 Event 类 | 直接改 runtime（结构类）或生成 Effect（节点类） |
| **ticket** | 准入账本发出的取餐码；它还不是回合 | RoleRuntime → scheduler 排队，叫号后变成 Turn |
| **pending** | 忙时唯一意图批次，多个触发合并 | RoleRuntime 持有，当前 Turn settle 时结算/重判 |
| **effect** | 角色之间改节点的唯一信息/命令对象 | `deliver_effect` → 目标 `RoleRuntime.receive_effect`；禁止 source==target |
| **turn** | 叫号后从执行到 settle 的一次完整工作 | scheduler grant → BUILD → GENERATE → COMMIT → DELIVER → SETTLE |
| **action / Say** | 回合结束后交给游戏执行的输出 | `outbound` 分发器 → `GameOutputPort` |
| **tool** | 回合内 LLM 调用的只读能力 | role agent 循环 → `ToolGateway` → `ToolResult/None` 回填模型 |
| **record / history / LLM message** | `Record(seq,kind,data)` 是权威有序记录；`HistoryEntry` 是写入时已渲染的角色视角条目；`Message` 只是模型请求消息 | Store 不解释 kind/data；History 在写入时决定 lane/text/trust；Context 只做 lane→Message 组装 |

要点：**激活不等于运行；ticket 不等于 turn；effect 改其他角色，action 驱动外部游戏，
tool 在回合内调用，say 是文本输出**。这些概念不能互相替代。

### 4.3 依赖方向（由架构测试守护）

| 模块 | 允许依赖 |
|---|---|
| `pipeline/` | conversation 合同模块 + runtime 门面 + 插件/角色装配 API + inbound/outbound/interfaces；`pipeline/factories.py` 是唯一可 import role context/provider/store 默认实现的位置；不 import graph/activation/scheduler 实现或 meeting |
| `studio/` | 只依赖 pipeline SDK 与自身；不 import conversation / inbound / outbound / interfaces |
| `interfaces/` / `inbound/` | conversation 合同模块 + role 合同模块 + 自身 |
| `outbound/` | conversation 合同模块 + role 合同模块 + interfaces + outbound |
| `conversation/meeting/` | 合同模块 + role 合同模块 + runtime 基类/执行机制 + scheduler 策略模块 + graph 作用域（subgraph；不含 graph 通信实现） |
| `conversation/` | conversation 合同模块 + role（不依赖 interfaces/inbound/outbound/pipeline） |
| `conversation/role/` | 仅 role 自身（不依赖 conversation 其他模块） |

依赖方向只有一条：**上层 → 下层**。`pipeline`（最外层）→ `interfaces/inbound/outbound`
→ `conversation` → `role`（最内层）。下层不得 import 上层；上下层共用的类型定义在
下层：role 与 conversation 共用归 role，conversation 与适配器共用归 conversation。

适配器可以 import **合同模块**来构造和读取数据，但不得 import **实现模块**
（runtime / role_runtime / turn / role 实现 / plugins 等）；游戏读写入口仍是
`runtime.py` / `session.py`，角色域入口是 `role/manager.py`。合同模块只依赖自己
所在层及更下层（TYPE_CHECKING 的纯类型导入不计）。游戏/宿主是更严格的一层：
只 import `pipeline` SDK；plugin 作者仍需 conversation 合同模块，不受此限制。

对话层内部：`graph` 与 `scheduler` 两两不依赖，也不依赖 runtime 执行机制 / plugins；
`role` 是最内层合同来源，graph/scheduler/plugins 只可读取 role 合同模块，不依赖
role 实现。`plugins` 不依赖 runtime 执行机制（runtime import plugins，反向会循环），
可用 conversation 合同模块 + role 合同模块 + `role/agent/tools.py` + scheduler 规则合同。`meeting`
依赖 runtime/scheduler 包、graph 作用域与合同模块（架构测试允许整个 runtime/scheduler
包与 `graph/subgraph.py`，不允许 graph 通信实现）；runtime/plugins 永不 import meeting。
执行机制统一收在 `conversation/runtime/`，护栏按 runtime 包前缀守护。

### 4.4 跨层读取规范

- 同层内部可以直接读数据；跨层读取只能调用目标层公开的管理者/查询接口。
- **role 域**：`Role` 是单角色状态与不变量所有者，并直接实现字段级修改命令；
  上下文、模型、记录、钩子与工具等依赖由构造方直接注入 `Role`，回合
  通过内部 `RoleAgent` 执行；`RoleManager` 是角色目录、生命周期与唯一跨层门面，
  `RoleStore` 负责角色记录的加载、重放与提交。runtime 只持有 `RoleManager`，
  通过 `view(RoleViewOptions)` 读取活角色（历史按需附带），通过 `records` 读取
  含已关闭角色的审计记录，通过 `apply`（字段补丁）写入，不获取活 `Role` 或原始
  `StoreProtocol`；单角色不变式仍由 `Role` 保证。节点内效果处理器在 RoleRuntime
  的串行入口中调用管理器命令。
- **plugins**：角色读 `RoleView` 快照（`runtime/views.py` 的 `RoleViewSet`），全量历史用
  `RoleViewSet.history()`，角色已知游戏视图用 `PluginViews.game.role_view()`；
  effect handler 通过 `EffectTarget.role_view/record_observation/update_card` 使用窄接口，
  运行时读 `runtime/views.py` 的 `RoleRuntimeView`（含 `current_ticket`）。没有第二种“只读角色”包装。
  `update_card` 只是卡字段的便捷入口，内部只调用 `RoleManager.apply`；目标角色有
  活跃 Turn 时也立即生效，下一次模型请求会读到新卡。
  `record_observation` 同样立即写入。运行期管理性卡更新
  （`update_role_card`）同样经过目标 `RoleRuntime.update_card`，不直接调用
  `RoleManager.apply`；manager 直连只用于离线恢复/重建。
- **pipeline**：只装配与传话，不返回活 `Role`；观察走公开查询。
- 测试与场景同样通过公开查询观察。

## 5. 合同、类型与代码规范

### 5.1 类型归属

| 位置 | 内容 |
|---|---|
| `conversation/role/protocols.py` | 角色层接口总入口：StoreProtocol、RoleStoreProtocol、ContextProtocol/ContextRolePort/ContextContributor、ProviderProtocol（可选 `stream` 为 duck-typed 能力）、ResponseParser/SayProjector、ResultRouter、ToolGateway、AgentTurnHost（含 commit_step 默认实现）、SayDeltaPort、RoleHooksPort 与六个 hook 回调、EventSink；实现仍在各子文件夹 |
| `conversation/role/types.py` | 角色层共享数据合同：Record、RoleCard（内容、内容字段常量、tuple 字段常量）、RoleState（card/configs/history/last_seq）、RoleView（card/configs/speech_count/last_seq；history 按 RoleViewOptions 填充）、RoleViewOptions（历史读取范围）、RolePatch（纯 RoleUpdate 集合；`from_card_mapping` / `history_append` / `history_entries` 命令辅助）、RoleUpdate（field/value；history 也是字段更新）、RoleWriter/RoleWritePolicy（模型/插件/宿主/内部写入边界与字段路径白名单）、HistoryEntry（已渲染视角条目）、HistoryObservation（投递侧感知事件）、Message、LLMRequest/LLMRequestOptions/LLMResponse/LLMStreamChunk、ContextBlock（position/depth/mandatory）/ContextPlanItem/AssembledContext（含 plan）、ToolCall/ToolResult、ParsedResponse、TurnToken/TurnPhase、StepDecision/StepMetrics/StepProduct/StepCommands/AgentTurnOutcome 与 role 自产事件；trigger_text 统一渲染开放触发载荷，is_assistant_speech 判定自身发言，to_jsonable 提供 JSON 投影，HeuristicTokenCounter/truncate_text_to_tokens 提供共享 token 估算 |
| `conversation/role/hooks/hook_bus.py` | 通用 HookBus（observe/transform/gate），由 EventStream / BoundaryHooks / RoleHooks 分别复用；事件名称映射归 EventStream |
| `conversation/types.py` | runtime / 插件 / 适配器共用的中性数据、事件总线、接缝载荷与准入投影：EventStream/EventStreamView、GameView、InspectionSnapshot（roles/topology/scheduler/usage/recovery 只读观察合同）、Activation/ActivationDecision（activate/reason）/ActivationStrategy、Effect/EffectCodec/EffectResult/EffectDrop/EffectReceipt、EffectTarget、InboundDrop、GameResponse/ActionDispatchError/OutputSink、StepResult（每步）/TurnResult（回合汇总）、AdmissionTicket/SlotState、PreparedStep、ActivationContext 等；StepOutput 在 runtime/output.py，ResolvedStep 在 runtime/turn.py，PendingActivation 在 runtime/role_runtime.py；Effect 是外部输入与节点操作的唯一合同；效果回合/内部取消构造在 effects.py，精确/通配权限解析在 permissions.py；role 不 import 本合同 |
| `conversation/effects.py` | 效果机制与默认效果实现：EffectRegistry/GenericEffectCodec、EffectGuardPlugin、install_card_updates |
| `conversation/actions.py` | 文本通道 `Say` + ActionCodec/DataclassActionCodec + 开放动作注册表 + 默认动作内容 Emote/MoveTo；role 只依赖 schema 协议 |
| `conversation/runtime/views.py` | 插件只读端口、records 接口与投影：RoleViewSet / RoleRuntimeViewSet / TopologyView / SchedulerView / PluginViews；`build_inspection_snapshot(runtime)` 把现有 snapshot 投影为稳定观察合同 |
| `conversation/turn_events.py` | runtime / 插件 / 适配器订阅的观测 schema；role 自产事件从 `role/types.py` 汇入 TurnEvent 联合（含 `RoleUpdateRejected`），`TURN_EVENTS` 保留为事件目录 |
| `pipeline/api.py` | 游戏/宿主公开合同面：只 re-export 下层已定义的对象（适配器端口、会话门面、角色/对话合同、能力协议、插件 API、`ContextBuilt`/`ContextBlock`/`ContextPlanItem` 与 `InspectionSnapshot`），不复制类型、不做别名 |
| `pipeline/__init__.py` | 完整 SDK 入口；`events` 是 `conversation.turn_events` 的模块别名，宿主可用 `from pipeline import events` 订阅，对象仍是下层同一批类型 |
| `pipeline/factories.py` | 默认实现工厂：OpenAI 兼容 provider、Memory/JSONL/SQLite store、标准上下文来源；唯一允许 import role context/provider/store 实现的 pipeline 文件 |
| `pipeline/session.py` | GameSession 门面与 `InteractionResult` / `RoleChange`：高层动词结果、送达原因与角色字段变更摘要；`environment` 组合 `perceive` + `update_card`；与 Pipeline 共享 `_RuntimeFacade` 的 runtime 薄转发 |
| `conversation/role/role.py` | 单角色主对象：card / history / 开放 configs + 高水位；运行依赖交给内部 RoleAgent，自身保留 records/role_store/tool_gateway/response_parser 等提交与 schema 引用；字段级 apply_patch 入口；历史只追加 |
| `conversation/role/services.py` | Role 写侧实现：字段事务、快照/恢复/重建与历史投影；不持有状态、不新增门面 |
| `conversation/role/manager.py` | 角色域唯一门面：目录、生命周期、apply、共享 hooks 与 role_factory 构造；打开时从 RoleStore 取得状态，关闭不 flush |
| `conversation/role/store/role_store.py` | RoleStore：角色记录编码、role_opened/role_snapshot 初始快照、load 重放、历史重建与原子提交；不持有活 Role |
| `conversation/role/agent/agent_loop.py` | AgentLoopResult、只读工具循环与降级 |
| `conversation/role/agent/streaming.py` | 可选 StreamingCompletion：消费 provider 增量、投影台词，并向 agent loop 暴露部分文本 |
| `conversation/role/agent/tools.py` | 工具实现中心：ToolDefinition / ToolRegistry / schema 校验、工具消息回填、文本工具信封与输出预算；ToolGateway 接口在 `role/protocols.py`，agent 是唯一执行消费者 |
| `conversation/role/agent/role_agent.py` | RoleAgent 回合引擎：context → provider → parse → tools → ResultRouter |
| `conversation/role/history.py` | 历史渲染注册表：event_kind/modality/relation → lane/text；默认渲染器与必达 fallback；插件可注册新感官 |
| `conversation/role/context/builder.py` | ContextBuilder 组装：从 `ContextSources` 取有序来源、渲染消息、追加临时块与调用可选压缩相位 |
| `conversation/role/context/sources.py` | 来源定义与管理：ContextSources 注册/撤销、按 `ContextPolicy` 过滤与同层排序；来源类只提取数据，`dialogue_sources` 提供默认目录 |
| `conversation/role/context/render.py` | 纯渲染函数：系统指令、世界观、角色卡、秘密、目标、已渲染历史、游戏视图与结构化角色状态；不定义来源身份、不注册来源 |
| `conversation/role/context/trigger.py` | 本轮触发处理：尾部消息渲染，以及隐藏触发观察的历史投影视图 |
| `conversation/role/context/compaction/compact.py` | 压缩定义与主流程：`CompactionRequest(history, max_chars, options)`、`CompactionStrategy`、`compact_history` 与错误 |
| `conversation/role/context/compaction/strategy.py` | 具体压缩策略：按字符预算、按最近轮次保留，以及共享的轮次切分 |
| `conversation/role/context/compaction/validation.py` | 结果适配与校验：把策略输出归一为 `Message` 元组并检查历史预算 |
| `conversation/role/store/record_store.py` | MemoryRecordStore / JSONL 提交标记日志 / SQLite WAL：最小有序记录实现，只认识 seq/kind/data |
| `conversation/scheduler/rules.py` | SchedulerRule 协议 + FifoRule/CompositeRule + ORDER/READY 策略类型 + causal/priority/aging/serial 安装入口 |
| 实现模块内部 | 只在该产出文件里使用的 DTO 与机器（如 Turn、OutputGateway） |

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
ActivationDecision 等接缝载荷留在 `conversation/types.py`。

类型归属服从依赖方向：**共用类型放更低层**。role 与 conversation 共用的类型在
`role/types.py`，由 conversation 反向 import；conversation 与适配器共用的类型在
`conversation/types.py`。role 通过 `role/protocols.py` 的 EventSink 与
ToolGateway 使用内部能力，不 import conversation 实现。

### 5.2 主要合同

#### 5.2.1 激活、投递与 Effect

- `Activation`：激活三态 `NEVER` / `AUTO` / `FORCE`。NEVER 只记录观察，不开回合、
  不调模型（默认，零 token 开销）；AUTO 先过全局硬闸门，再执行角色级策略；
  FORCE 必须开工，跳过激活策略。忙时 AUTO 只过全局闸门并进入软 pending；
  FORCE 进入硬 pending，只有 `preempt=True` 才在提交点前中止当前 Turn。
- `ActivationDecision(activate, reason)`：一次激活裁决与可观测原因。
  `activate` 决定是否开工；策略不能代替发送方承诺“必做”。
  `ActivationStrategy` 是接收 `ActivationContext`、返回该决策的可调用合同。策略
  非法返回值或异常按否决处理；链聚合 deny-wins，允许时保留带原因的一方。默认
  策略绑定所有未覆盖角色，角色级策略通过 `set_role_activation_strategy` 覆盖；
  `register_activation_policy` 注册的是全局硬闸门。数值阈值只能存在于策略内部，
  不进入裁决合同。
- `Effect(source_id, target_id, kind, activation, preempt, message_role, reason,
  idempotency_key, data, meta)`：
  外部输入与节点之间修改状态、交流或请求工作的唯一数据合同。`source_id` 为空表示
  管理者/外部来源，否则是角色节点；核心内置 kind 只有 `perceive` / `cancel`。`data`
  给 handler 与触发文本，`meta` 给调度/插件；`activation` 始终非空且默认 `NEVER`，
  `preempt` 只允许与 `FORCE` 搭配，表示当前 Turn 在提交点前时是否中止它；
  `message_role` 只作为本次 trigger 的呈现提示；历史中的 lane 由 `HistoryObservation`
  的 event_kind/modality/relation 在写入时决定。handler 接收窄 `EffectTarget`（只读角色视图、
  感知记录、白名单卡更新与取消），
  不暴露活 `Role`，可同步或异步返回 `EffectResult(request_work, ...)`。角色不能把
  effect 指向自己；`source_id == target_id` 在投递入口以 `self_target` 拒绝。
- `EffectReceipt(accepted, reason, turn_result)`：可信 `deliver_effect` 的回执。
  accepted 只表示 handler 受理，不表示一定启动回合；激活闸门否决时
  `accepted=True` 但 `turn_result=None`（reason=`gate_rejected`）。软/硬 pending 的
  调用方回执在 pending 真正结算后落地：合并或取消为
  None，出票则为真实回合结果。handler 异常被隔离为 `accepted=False/reason=handler_error`，
  不会截断已提交回合的输出。Turn 内发送 effect 使用 `wait=False`（只取受理回执），
  外部 perceive 默认等待回合结果。
- `EffectDrop(effect, reason)`：输入或路由中间件带原因丢弃 Effect；返回 None 则记录
  `route_drop`，中间件异常则记录 `route_middleware_error`。
- `InboundDrop(event, reason)`：入站中间件对任意信号的通用丢弃结果，不是节点操作。
- `AudienceResolver`：可调用的受众解析契约，把 `EngineEvent.audience` 解析为收件角色；
  广播适配器只负责展开。

#### 5.2.2 游戏接入与外层回执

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

#### 5.2.3 外部输入、开放数据与渲染标签

- `Effect` 作为外部输入：内容、激活原因文本与新增变量全部进入开放 `data`；`meta`
  透传给调度/插件，并承载 `event_kind/modality/relation/identified/source_kind/trust/event_id`
  等历史渲染标签。`activation` 默认 NEVER（只记录），`message_role` 仅决定本次 trigger
  的尾部呈现。门面 `perceive_role` 默认 AUTO（廉价闸门裁决），`direct_event` 助手默认
  FORCE + user；广播 `EngineEvent` 默认 NEVER + system，并透传可选 `idempotency_key`。
  广播的幂等键按收件人展开（`key:role_id`），否则 runtime 的全局幂等账本只会放行
  第一个收件人；事件级 `trace_id` 仍取原键，同一广播的多次投递共享一条因果链。
- `HistoryObservation(event_kind, content, modality, relation, identified, source_id,
  source_kind, trust, turn_id, step, event_id, meta)`：投递层交给 history 的中性感知事件。
  `event_kind` 描述发生了什么（speech/action/world_event/message/...），`modality` 描述
  听觉/视觉/触觉等通道，`relation ∈ self/direct/observer` 描述目标角色与事件的关系。
  History 在写入时把它渲染成角色视角条目，不保存原始 event 的第二份副本。
- `HistoryEntry(kind, payload, source_id, turn_id, recorded_at, seq, lane, trust,
  relation, step, event_id, meta)`：已渲染的角色视角历史条目；`payload` 是唯一保存的渲染内容
  （通常 `{"text": ...}`），`text` 只是只读投影。`lane`/`relation` 在写入时确定，
  context 不再根据 kind/source 重新判断 user/system。`seq` 是 `msg_append` 的
  全局记录序号；生产代码使用 speech/message/action/world_event/silence/
  tool_result/summary 等事件种类。
- `Message(role, content, tool_calls, tool_call_id)`：纯 LLM 请求消息，由 contributor
  从历史与当前触发载荷渲染。
- `RoleCard` 保留默认对话字段，同时提供开放 `data`；自定义角色变量与卡更新进入 `data`。

#### 5.2.4 上下文与模型

- `ContextPolicy` 保留字符/token 预算、`allowed_sources`、层内排序 `source_order`
  与刷新/压缩参数；来源专属参数进入 `options`。依赖 `ContextContributor` 的
  `position/depth` 在历史前后或历史尾部插入，`mandatory=False` 的块可在预算
  不足时丢弃；`AssembledContext.plan` 与 `ContextBuilt.plan` 提供逐项 token 统计。
- `ToolPolicy` 固定白名单、`max_rounds`、`max_calls_per_round` 与单次超时；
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
- `ContextBuilder.compact` 是显式压缩相位；字符预算下未注入 compactor 时不裁剪，
  token 预算下总会按预算截断。策略接收
  `CompactionRequest(history, max_chars, max_tokens, token_counter, options)`
  （唯一 APPEND_ONLY 块）并返回替换后的历史元组，看不到 system、SLOW、VOLATILE 与
  trigger。builder 计算“总预算 - 非历史层”的历史预算；optional 块可丢弃并在
  plan 标记，mandatory 仍超预算才失败。压缩是 prompt 视图操作，不修改
  Role.history 或 Store。
  `AssembledContext(blocks, trigger, plan)` 的 messages 由 blocks 顺序拼接，
  并把 `before_history`/`after_history`/`in_chat(depth)` 注入应用到历史前后或
  历史尾部，最后追加 trigger，避免消息与块两份状态不一致。每个 `ContextBlock`
  带 `TrustLevel`（system/game/agent/untrusted）；非 SYSTEM 来源由 builder 加
  数据边界前缀，SYSTEM 来源保持原内容。optional 块超预算时按注册逆序丢弃并在
  plan 标记 `dropped`，mandatory 仍超预算则压缩失败。
- `LLMRequest(messages, model, temperature, max_tokens, timeout_seconds, tools, data)`：
  单次模型请求；model/max_tokens 是显式路由与输出预算，data 是 provider 专有扩展，
  核心不解释。`LLMRequestOptions` 是 `before_llm_request` 的唯一载荷，只包含路由与
  执行参数，不包含 messages，避免 hook 改写实际 Prompt 后与 ContextBuilt/路由上下文不一致。
- `LLMResponse` 是完整响应；`LLMStreamChunk(text, response)` 是可选流式块，文本增量
  只用于提交前投影，最后一个块的完整 `LLMResponse` 才是解析、提交与记录依据。
  `LLMResponse.stop_reason` 是 provider 归一化结束原因；`length/max_tokens` 时
  整批工具、动作、效果与角色更新都不执行，只提交已说台词。
  provider 可选实现 `stream` 方法（`OpenAICompatProvider` 已实现）；Routing/Retrying/
  Fallback 在内部不支持流时退化为单个完整块，流式路径不重试已开始的输出。
- `ProviderCapabilities(model, modalities, context_window)` 是 provider 的可选能力
  声明；`FallbackProvider` 按显式模型优先、路由顺序回退，并在每次尝试前按目标
  provider 的能力裁剪工具历史与上下文窗口。能力未声明时保持原请求。
- `SayProjector.feed(delta)` 由 `ResponseParser.stream_projection()` 提供：默认解析器
  在纯文本直接输出，在 JSON 信封只提取顶层 `say` 字符串并完整解码转义；动作、效果、
  角色更新和未知字段不预览。`SayDeltaPort.say_delta` 是 RoleAgent 到 Turn 的窄投影口，
  输出失败不阻断模型生成。
- `ParsedResponse(say, actions, effects, role_updates, tool_calls, data)`：模型格式解析后的中间响应；默认 JSON 只含已声明顶层字段，未知字段拒绝；`role_updates` 是字段级 RoleUpdate，字段白名单由 Role 在提交时校验；
  actions/effects 仍是原始规格，tool_calls 只存在于 RoleAgent 工具循环，data 保留
  新协议的开放字段。`ResponseParser` 同时拥有 schema 与 parse，纯文本默认作为 say；
  parser 与 `ResultRouter` 由装配期注入，不属于 RoleHookAPI 的相位覆盖栈。
- `GameResponse(say, actions)`：Runtime 完成动作解析后交给游戏的最终输出，不携带
  effects/tool_calls，避免本地语义与对外命令再次混淆。

#### 5.2.5 准入、回合与调度

- `PendingActivation(trigger, triggers, meta, observation_seq, required, reason,
  enqueued_at, futures)`：忙时唯一意图批次；`required=False` 是 AUTO 软待定，可在 settle
  按知识水位合并或按策略否决；`required=True` 是 FORCE 硬待定，必须跑。
- `AdmissionTicket(token, trigger, observation_seq, meta, enqueued_at,
  required)`：准入账本交给调度器的取餐票；叫号前还没有 Turn。`role_id` 由
  token 派生；`ticket_id` 与 token.turn_id 共享同一字符串；`observation_seq`
  是触发观察的 history 序号，供 BUILD 从历史投影中排除重复输入；`required`
  标记必跑工作（来自 FORCE 或合并出的硬批次）；`enqueued_at` 使用单调时钟，
  供 aging 按实际等待时间排序。
- `TurnToken(turn_id, role_id, turn_seq, generation, trace_id)`：回合身份；generation
  只淘汰本节点旧回合，trace_id 关联同一因果链。
- `TurnPhase`：IDLE → BUILDING_CONTEXT → REQUESTING_LLM → PARSING → READY →
  COMMITTING → DELIVERING → SETTLING；COMPLETED/ABORTED 为终态。
- `AgentTurnOutcome`：RoleAgent 的回合级汇总（最终 ParsedResponse、指标、知识水位与
  上下文版本）；逐 step 提交与交付已由 Turn 完成，产物不再重复携带 StepProduct/上下文块。
  tools 只读，不产生工具副作用事实。
- `PreparedStep`：持有 StepProduct 的提交前 step；S11 策略可改写整个产品或拒绝，
  但不得改写 token/ticket 等回合身份；`role_id` 是由 token 派生的只读身份。
- `RoleHookContext`：角色钩子只接收 TurnToken；role_id/turn_id 由 token 派生，
  避免重复身份字段。
- `ResultRoutingContext`：路由模型结果时的只读上下文；role_id 由 token 派生，
  包含 token、trigger、role_view 与完整 assembled_context。
- `ToolLoopState`：当前响应与本批工具交换；`tool_loop_continue=False` 时结束工具循环。
- `StepResult(step_index, response, executed, blocks, effects, metrics)`：一个 step
  的提交/交付结果；`spoke` 由 executed 中的 Say 派生。
- `TurnResult(role_id, turn_id, turn_seq, steps, knowledge_upto, metrics)`：回合汇总
  与 `TurnCompleted` 载荷；`response`/`executed`/`effects`/`spoke`/`blocks`/
  `step_index` 全部由 `steps` 派生，不保存第二份状态。

#### 5.2.6 角色写入与错误

- `StepProduct(role_patch, commands)`：一个 step 跨层传递的完整产物。
  `RolePatch(updates)` 是字段级 RoleUpdate 的原子集合，history 也通过
  `RoleUpdate("history", ...)` 表达；提交后返回的 history 更新带真实 seq。
  `StepCommands(say, actions, effects)` 包含交给 Runtime 的外部命令规格。
  COMMITTING 由 `RoleManager.apply` 调用 `Role.apply_patch`，DELIVERING 只消费
  Runtime 已解析命令。
- `RoleUpdate(field, value)`：字段级修改；field 直接对应 Role 的直属属性。
  写入范围由 Role 校验，history 只追加；`RoleManager.apply(RolePatch, writer=...)`
  是唯一写入口。
- `RoleWriter` / `RoleWritePolicy`：按写入来源限定字段路径。`model` 默认只允许
  `card.data`（可在装配期增加 `card.goals` 等）；`plugin` 默认允许全部卡内容字段
  与 `configs`，`internal` 只允许历史追加，`host=None` 不限制。模型
  `role_updates` 在解析后、`after_parse` 前过滤；插件/宿主/内部写入在
  `Role.apply_patch` 提交点校验，越界整体拒绝。
- `RoleError`：角色域错误基类；`TurnAbortedError` / `ResponseParseError` /
  `RoleUpdateError` 等派生；压缩模块内的 `ContextCompactionError` 同样继承它，
  插件可自定义子类。

### 5.3 命名约定

- `Effect`：角色之间改节点的统一命令；`EffectResult(request_work, reason, detail)`
  是 handler 返回值（只表示是否请求进入激活裁决）；禁止自目标。
- `Effect` 外部输入：稳定控制字段与开放 data 分离；不存在单独的感知信封。
- `AdmissionTicket`：准入账本交给调度器的取餐票；叫号后由 `Turn` 消费。
- `PendingActivation`：忙时唯一意图批次（多触发合并、多回执共享）；由 RoleRuntime 持有，不归插件。
- `TurnToken`：回合身份；`Turn` 自身持有 phase、中止标志与 step 流状态。
- `TurnPhase`：单回合观测相位；`SlotState`（types.py）：角色账本只读投影
  （idle/pending/queued/running）。
- 没有 `TurnRequest`、`ReplaceContext`、`TurnRunner` 这些旧名；没有
  flow/epoch/barrier 时序机。

### 5.4 字段、方法与 docstring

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

### 5.5 文件命名

- 文件名描述内容，不描述流程阶段：`role_agent.py`（不是 turn.py）、
  `precommit.py`（不是 gates.py）、`causal.py`（不是 ordering.py）。
- 同一层内的实现文件 basename 唯一，避免 `ports.py` / `turn.py` 这类散落同名。
- `api.py` 与 `types.py` 是按层命名的公开入口/类型枢纽，允许跨目录同名；
  归属由所在目录表达（如 `plugins/api.py`、`interfaces/api.py`、`role/hooks/api.py`）。
- 测试场景名必须能独立辨认，不能只沿用插件名。

## 6. runtime 执行机制

### 6.1 先看餐厅比喻：激活 ≠ 运行

把角色想成一家餐厅的顾客：

- **有钱（激活请求被接受）**：只说明它想吃，不等于能坐下吃。
- **取餐码（AdmissionTicket）**：它进入全局调度器排队；这时还没有 Turn。
- **叫号（scheduler grant）**：调度器告诉它可以取餐；RoleRuntime 在此创建 Turn。
- **拿筷子（Turn.BUILD）**：叫号后才组装上下文；排队期间到达的观察此时才被看到。
- **吃饭（GENERATE / REVIEW / COMMIT / DELIVER）**：模型生成、提交、交付。
- **吃完离桌（TurnSettled）**：Turn 真正结束，RoleRuntime 才放行下一张票。
- **等这桌吃完再上（pending）**：角色级唯一意图批次；当前 Turn 已经看到该
  观察时，settle 时按知识水位合并掉，不重复开回合。
- **传菜口（effect）**：只能端给别的角色；`source_id == target_id` 直接拒绝，
  没有“端给自己”的边。

一句话：**RoleRuntime 管准入（有没有钱、有没有票、下一号何时放），Scheduler
管叫号，Turn 管吃饭（执行与结算）**。RoleRuntime 不能自带调度器；Turn 也不能
直接向调度器要票，新工作必须回到 RoleRuntime 申请。

### 6.2 单角色门面

`SingleRuntime` 是单角色对话的对外门面；多角色会话由 `MeetingRuntime` 在其上编排。
游戏接入方应优先使用更外层的 `GameSession`，由它封装 `Pipeline` 与输入适配器。
`GameSession` 与 `Pipeline` 共享 `_RuntimeFacade` 的 runtime 薄转发；Pipeline 额外
保留 events/records/runtime/roles 与 close，GameSession 额外保留宿主生命周期、
输入适配与高层动词。方法分五组：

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
  `list_role_runtimes` / `inspect` / `snapshot`。`get_role_records` 返回角色权威记录流，
  不暴露活 Role；`inspect()` 返回稳定的 `InspectionSnapshot`
  （roles/topology/scheduler/usage/recovery），GameSession 与 Pipeline 同名转发，
  宿主调试面不应再自行解析内部 snapshot。
- **令牌**：`new_turn_token`；序号从记录水位之后开始，避免重启复用
  `turn_id`；序号只做观测戳与稳定排序，无因果语义。
- **准入投影**：`RoleRuntime` 的 `slot_state` 为 idle / pending / queued / running；
  `pending` 不占调度，queued 表示已持票等叫号，running 表示活跃 Turn。

`update_edge` 由 Runtime 转给 `Graph`；`Graph` 只改拓扑并发 `EdgeChanged`，
权限丢失等取消动作由 `ChannelRouting` 订阅后自行投递 cancel effect；
`set_permission`/`remove_permission` 与改边对称，同样触发撤权对账（经跟踪任务
投递内部 cancel，`wait_idle` 会等待）。入站 boundary gate 由 Pipeline 注入 runtime，
所有 submit/perceive 路径都先过 gate；边界闸门必须返回 bool，None/0/异常均按拒绝处理。
`close_role` 先禁止新输入、清 pending、撤排队票，默认 drain：
让活跃 Turn 完成提交/交付，超过 `drain_timeout` 才强制取消；票已被调度器取走但
Turn 尚未建立的窗口同样等待落地并受同一超时约束，不能让关闭无限等待；归档成功后
才拆除拓扑与 Runtime，失败时重新启用节点（已清除的 pending 与排队票不恢复）。
`SingleRuntime.close` 使用 `drain=False`
避免整体退出被单个模型请求拖慢。
取消期间若排队票或活跃 Turn 已提交，按实际 Turn 发 `CompensationNeeded(close_postcommit)`。
`SingleRuntime.close` 先取消并等待插件后台任务，再批量关闭角色与调度器；
`GameSession.start` 只启动可选适配器且重复调用幂等；`GameSession.stop` 按
wait_idle → runtime close → preset close → adapter stop 的顺序清理，只执行一次，
停止后拒绝重新启动。`pipeline/channels.py` 的 `ChannelPlan` 只保存边/权限数据，
应用时逐条走 `update_edge`。

SingleRuntime 私有持有 `Graph`、`ActivationBindings` 与 `Scheduler`；创建角色时把
`ActivationBindings` 与调度器注入 RoleRuntime，由账本按 role_id 裁决，自身不解释
全局/默认/角色策略的合并。
Runtime 在 `TurnCompleted` 调用 `Graph.transmit_turn`，在 `TurnAborted` /
`TurnSettled` 调用 `Graph.finish_turn`；Graph 组织有向边，propagation 只使用
runtime 提供的 delivery port 分发，不自行创建后台任务。
Pipeline 只调用 runtime 的 `update_edge` / `install_graph` / `install_activation` /
`install_causal` / `install_priority` 等门面，不直接 import 这三类实现。
scheduler 的安装函数集中在 `scheduler/rules.py`。

Pipeline 对外提供同名薄封装（`submit` / `submit_batch` / `perceive_role` /
`open_role` / `close_role` / `update_edge` / `enable_channel_permissions` /
`direct_speech` / `set_channel_permission` / `cancel_role` / `deliver_effect` /
`set_default_activation_strategy` / `set_role_activation_strategy` / `wait_idle` 等）。
`GameSession` 对外提供同一组薄封装（含 `register_context_source`），并增加引擎事件
适配与可选状态导入导出。组合根只公开 `events` / `records` / `runtime` / `roles` 四个
装配期访问点（订阅、审计、扩展方法与离线重建）；分发器、边界钩子与各注册表是内部件，
外部经门面方法使用，不直接 reach-in。
`make_role_hooks_api` 在 Pipeline 组合根创建，
runtime 不再装配角色服务。cancel 无论内外都走控制旁路；内部取消另带
`meta.runtime_internal=True` 与空 source，避免与任意角色 id 发生自目标碰撞。节点在
获得接收入口锁后会再次检查 enabled/role 是否存在，关闭期间已排队的 effect 不得继续
写入；runtime 关闭后投递统一以 `runtime_closed` 拒绝。

#### 6.2.1 开发者高层动词（GameSession）

`GameSession` 在低层转发之上提供一组面向游戏/剧情的原子动词；`Pipeline` 仍只做
组合根与低级转发，不复制这套 API。返回值统一是 `InteractionResult`（`delivered`、
`reason`、`turn`、`changes`，以及 `replied`/`say` 便捷属性）。

| 动词 | 语义 | 关键分支 |
|---|---|---|
| `receive(role, payload, ...)` | 全参数逃生口 | `activation` 三态、`interrupt`、`message_role`、`history`、`meta`、`wait` |
| `tell(role, text)` | 只记录事实，不请求开工（NEVER） | 历史标签/meta/幂等键 |
| `notify(role, text)` | 记录消息，由角色策略决定（AUTO） | 受众、匿名、传播控制 |
| `ask(role, text)` | 必须开工并返回回合（FORCE） | `interrupt` 抢占、受众、传播控制 |
| `speak(role, note="")` | 无外部消息，主动开工 | 受众、匿名、`interrupt`、传播控制 |
| `say(source, targets, text, ...)` | 外部剧本台词直投目标 | `targets=None` 全场、匿名、`activation`、传播控制 |
| `announce(text, roles=None, ...)` | 向一组角色广播环境消息 | 默认 NEVER、逐角色幂等键、受众/匿名/抢占、传播控制 |
| `environment(kind, data=None, ...)` | 通用环境事件；kind/data 开放、可选 patch、收件人与回应受众/传播控制 | 默认 NEVER；patch 经 `update_card`、感知经 `perceive`；`reply_audience/whisper/max_depth/speech_activation/interrupt` 与 receive 同义 |
| `connect/disconnect(a, b, ...)` | 边 + 权限一次配置 | 双向、can_respond、visible、writes、max_effects、transform |

- **传播控制**：`max_depth` 限制本回合发言的传播层数（`0` 表示只输出给游戏、
  不传给其他角色；per-turn 值不超过全局上限），`max_depth` 随 speech effect
  继续传递。`speech_activation` 决定当前这一层听众 `NEVER` 只听、`AUTO` 可回、
  `FORCE` 必须回；它不向下一层复制。`Effect` 的外部语义不变。
- **受众与匿名**：`audience` 是角色 id/可迭代/None（`say` 的 None 表示全场），
  `whisper=True` 只改变身份呈现；定向受众在叫号后、Turn 执行前绑定，支持实名
  定向与匿名定向。未知/不支持的受众在投递点 fail-closed。
- **说话者来源**：可见 speech 与被识别输入的 trigger 载荷补 `source_id`；匿名
  定向发言与 `identified=False` 输入不补，避免破坏悄悄话。听众历史仍按
  `HistoryObservation` 渲染，trigger 只补模型需要的来源。
- **角色变化**：`InteractionResult.changes` 汇总本次回合已提交字段与写入边界
  拒绝的字段/原因；模型越界更新发 `RoleUpdateRejected` 事件，不再只留日志。
- **剧本台词**：`say` 不写来源角色自身历史，也不经过输出 adapter；它是游戏
  已知的外部台词，展示/字幕由游戏侧负责。`speech` kind 仍需要 graph 传播组件
  （standard 默认包含）。
- **权限字段**：`connect` 的 can_respond/visible/writes/max_effects 由通道权限
  组件执行；standard 只建边，full 或显式 `enable_channel_permissions` 后才拦截。
  改边配置随 routing 安装常驻同步进权限表，后启用的边不会丢配置。
- **合批**：pending 合并时受众取交集、任一方匿名即匿名；`max_depth` 取最小，
  `speech_activation` 按 NEVER > FORCE > AUTO 的保守顺序合并；恢复票据携带
  合并后的 meta。`tests/examples/story_demo.py` 是这组动词的三幕示例。
- **环境事件**：`environment` 不新增 effect kind；`kind` 写入 perceive data 的
  `kind` 字段，`patch` 走标准 `update_card`（字段级替换，需要 `card_updates`
  组件），感知与补丁是两个 effect，不做跨 effect 原子性承诺。每个收件人用
  `event_id:role:patch` / `event_id:role:perceive` 独立幂等；`patch` 的 `data`
  字段是整体替换，需要合并时由游戏读视图后传完整值。

### 6.3 回合生命周期

```text
外部 Effect（原因文本由投递方写入 data）/ 插件 Effect
  → submit 信号先过 inbound middleware + boundary gate（直接 perceive 只过 gate）
  → 目标节点 receive_effect（每节点串行）
  → EffectRegistry 分发 → EffectResult
  → 若请求开工：NEVER 只记录；空闲时 AUTO 先过全局硬闸门再执行角色策略；忙时 AUTO 只过全局闸门并进入软 pending，角色策略留到 settle；FORCE 跳过策略并进入硬 pending；preempt 决定是否在提交点前中止当前 Turn
  → pending（软/硬待定）或 AdmissionTicket + TurnToken（取餐票）
  → Scheduler 排队；grant 前没有 Turn
  → 叫号：RoleRuntime 创建 Turn（step 容器）
  → 每个 step：RoleAgent context → provider（可选 stream）→ ResponseParser → ResultRouter
  → StepProduct → PreparedStep → S11 提交前策略 → 校验 generation
  → Runtime 解析 actions/effects → ResponseParsed(step)（仍为 READY，可取消）
  → 重新校验 generation/abort/revision → COMMITTING：Role.apply_patch(RolePatch) 原子更新 + records(step)
  → RolePatchCommitted(step) → DELIVERING：发送本步 effects → OutputGateway 交付本步 say/actions
  → 若有 tool_calls：执行只读工具，结果回填 transcript，进入下一步
  → 无工具调用的最终 step 后进入 SETTLING：TurnSettled 结算 pending，才放行下一张票
```

一个 Turn 可以包含多个 step（每次模型响应一个）。每个 step 的 say/actions/effects
先提交并交付，再执行该响应的 tool_calls；工具轮的 say 也是真实台词，不是内部
草稿。开启 `stream_say` 时每步的增量直接投影，该步提交后关闭本步流，下一步开
新流。世界视图过期时只保留已流出的 say 作为部分 step，actions/effects/role_updates
丢弃；precommit 拒绝同样只保留已说台词。后续 step 失败不回滚已提交 step：Turn 以
`steps_committed` 中止并只补偿当前步；已提交 step 的恢复只 repair，不 restart。
provider/解析失败转为部分 step 正常提交；显式中止把当前已说台词作为部分 step 写入
最小历史。

`turn` 不是“排队中的请求”，而是叫号后的执行生命周期；相关类型各司其职：

- `TurnToken`：身份与准入代号；
- `AdmissionTicket`：叫号前的工作凭证；取消它不会产生 Turn；
- `PendingActivation`：忙时唯一意图批次，由 RoleRuntime 持有；
- `Turn`：执行状态唯一所有者，持有 phase/令牌/中止标志与 step 流状态，
  step 容器（每步 COMMIT/DELIVER 后继续或结束）；
- `AgentTurnOutcome`：RoleAgent 的回合级汇总（最后响应、指标、最后版本）；
- `StepResult`：每步的提交/交付结果；`TurnResult`：对外聚合视图，`steps` 保存每步，顶层 `response` 取最后一步；
- `TurnPhase`：单回合粗粒度观测。

### 6.4 单票、pending 与数据完整性

- 节点状态：idle / pending / queued / running。pending 是有工作意图但未持票；
  queued 是已持票等叫号；running 是活跃 Turn。
- 新激活到达忙节点：AUTO 只过全局闸门，进入软 pending；FORCE 进入硬 pending，
  其中 `preempt=True` 在提交点前中止活跃 Turn，提交点后只报告 `too_late` 并等待
  当前 Turn 收尾。所有意图先写观察；Turn settle 时软意图按知识水位合并或重判，
  硬意图必须跑。二次裁决（异步策略）让出控制权期间若有新输入出票或发生取消，
  settle 复查取消纪元与 busy，把本批次丢弃或重新合并进唯一 pending，不产生同角色
  双票。核心只保存一个 pending 批次，不保存工作项列表。
- 新激活到达非忙节点：直接发票；若已有 pending，则新激活取代 pending。
- 单票单回合是核心 invariant；同角色多请求/排队不交给插件。

数据完整性机制（缺一不可）：

1. **先记录后排队**：观察先追加 `msg_append` 记录并立即提交，请求只是可丢弃工作意图 →
   排队/中止或激活拒绝都不丢已到达信息。
2. **generation**：换排队票/中止意图会递增 generation 使旧工作失效；活跃 Turn 不中途
   失效，等旧 Turn settle、新票 admit 时再递增；S11 后、ResponseParsed 异步观察后、
   Role.apply_patch 前重新校验，过期 LLM 结果绝不提交。
3. **每节点接收入口串行**：effect handler 与观察写入在入口锁内保持 last-wins；
   激活策略/闸门与事件广播移到锁外，裁决回来后在账本段复查取消纪元再出票。
   cancel 走控制旁路，不等待慢 handler/策略持有的入口锁。
4. **原子提交点**：Runtime 命令解析与 ResponseParsed 保持在 READY；重新校验后才进入
   COMMITTING，由 RoleManager.apply 调用 Role.apply_patch。保存失败时撤销卡/配置/历史/seq
   且不发布提交事实，之后才发送 effects 与输出；RolePatchCommitted 持独立快照，观察者
   不能修改活角色历史。
   记录追加失败会回滚 card/history/高水位。
5. **ticket 生命周期**：排队票取消只发 TicketCanceled，不产生 TurnAborted；
   发票后尚未入队的票也由账本标记取消，`_execute` 在调度器容量等待前后复查
   取消标记，跳过入队并落定回执；撤票事实按 ticket_id 幂等落账一次；
   新 FORCE 在有排队票但无活跃 Turn 时换票重发；`preempt` 才在提交点前中止
   活跃 Turn；显式 cancel/close 才按 phase 发 TurnAborted 或 CancelTooLate。
6. **settle 围栏**：Turn 在输出交付完成后发 TurnSettled；在此之前 RoleRuntime
   不放行下一张票，因此不会出现同角色双回合。取消纪元覆盖二次裁决窗口：
   `cancel(all)`/关闭丢弃批次，`abort`/`cancel(turn)` 保留批次但不立即出票。
7. **pending 水位**：handler 执行前后比较 `role.last_seq`，任何 effect 新写的观察都带
   实际 seq；Turn 在 BUILD 记录 `knowledge_upto`，settle 时 `observation_seq <=
   knowledge_upto` 的软 pending 被 ActivationMerged 合并；硬 pending 不受水位影响，
   必须再跑一轮。被更新意图/取消/关闭取代的 pending 发 ActivationDropped，从未出票。
8. **补偿事实**：`CompensationNeeded.kind ∈ {output_failed, close_postcommit}`；
   核心只发事实不补偿。tools 只读，改变游戏状态统一走 actions。
9. **投影读**：上下文读 `history_snapshot`；条目 seq 就是 `msg_append` 的全局记录序号。
10. **回执落地**：被换票/取消的 submit 回执以 None 结束；软/硬 pending 的调用方回执
    在真正出票后落地。调用方取消等待只取消 future，不撤销 required pending 的工作。
11. **孤儿 pending**：没有票/回合/在途结算的 pending 不会自动运行；
    `wait_idle` 直接返回，软孤儿等下一条输入或显式处理，硬孤儿保留在账本并
    出现在恢复报告/快照中。

`ResponseParsed` 与 `TurnCompleted` 对外发布深拷贝载荷，观察者修改事件不能改写已解析
输出、已提交历史或返回结果。EventStream 发行事件时复用 HookBus 的观察表快照：退订
不会跳过当前事件，新订阅不会接收当前事件。

已交付输出物理上不可撤回；核心只发补偿事实，这是诚实边界。

### 6.5 Scheduler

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
  `scheduler/rules.py` 集中提供 `install_causal` / `install_priority`。
  MeetingRuntime 通过 runtime 的 `set_scheduler_base_components` 组合因果 READY
  与 aging ORDER，并用 `attach_causal` 绑定策略，不再直接访问 `_scheduler`。
- CausalGuard 在 Effect 路由阶段拒绝因果环；依赖回合正常完成（TurnCompleted）后才满足，
  部分提交与多 step 中间提交不放行；依赖中止时既有
  工作保持持留，新的依赖工作以 `dependency_aborted` 拒绝；非法 `depends_on`
  在路由阶段以 `dependency_invalid` 丢弃，在 READY 阶段保持持留。
- 换票/取消时 `cancel_queued(role_id)` 原子撤已入队票（无活跃 Turn 的换票路径）；
  发票后入队前的窗口由 RoleRuntime 取消标记覆盖，`wait_idle` 等待对应 `_execute`
  任务落地。
- 调用方取消 `schedule` 会移除尚未叫号的票，不会在后续空槽时幽灵执行；重复票号与
  关闭后的新入队直接拒绝。`Scheduler.close` 取消并等待在途执行器退出。
- 可选 `max_queued` + `queue_policy`（discard/stall）提供有界背压；discard 抛
  `QueueFullError`，RoleRuntime 写 `ticket_canceled` 与 `input_dropped`，不会留下
  可被启动对账误判为崩溃的 admitted 票；stall 等待容量，可另设超时。
- `wait_idle`：等待活跃 Turn、可派发票与在途 settle；被 READY 规则持留的票不算忙，
  单独存在的孤儿 pending 也不算忙。角色账本用“活跃 Turn / 可执行票 / 在途结算”
  谓词与事件等待，调度器状态变化负责唤醒发票后入队、叫号与结算窗口。

### 6.6 输出

- 回合提交即交付：先完成先输出，不等兄弟回合、不打包批次。
- 模型声明的 effect 由 Turn 盖 `origin_turn_id`；`source==target` 的自目标效果
  在投递入口拒绝；路由丢弃或 handler 不受理时不计入 `TurnResult.effects`，
  attempted/dropped 计数保留审计信息。
- Turn 内 effects 以 `wait=False` 发送：只取受理回执，不等待目标 Turn，避免自锁
  和跨回合同步阻塞。
- `OutputSink.dispatch(role_id, response, turn_id, step, trace_id)` 逻辑交付一个 step；
  `step` 与 `trace_id` 是可选的观测关联字段；失败发补偿事实。
  网关交给 sink 的是独立响应副本，返回的执行动作也会复制为结果快照，外部适配器
  不能通过嵌套动作反向改写 `TurnResult`。
- 文本与动作属于同一 step 的逻辑输出。提交前台词流式是外部呈现优化：输出端口可选
  实现 `stream_say(role_id, fragment, turn_id)`，收到的是增量片段；完整 `Say` 仍是
  唯一执行事实。最终 dispatch 用 `StepOutput.say_already_streamed` 去重（完整 say 与已流文本
  相同才跳过），并把 Say 计入 `executed`、`ActionExecuted`、传播与历史。传播按 step
  汇总实际执行的 Say；同一句被流式拆成前缀/后缀时，若直接拼接等于本步完整 say 就
  还原为一条连续话语，step 之间仍用换行连接。不承诺跨回合物理串行。
- 流式阀门的边界动作闸门只在首段执行一次：流一旦开始无法撤回；未流出时仍走完整 Say
  的正常闸门与执行路径。动作与效果从不流式执行，仍按完整结果交付。
- `ActionDispatcher` 中途失败抛 `ActionDispatchError`，携带已执行前缀与失败动作；
  `OutputDispatchFailed` 与 `CompensationNeeded` 保留这些事实，不能把已执行动作清空。
- 空输出（`say` 为空且无动作）跳过交付，但仍发 `TurnCompleted`。
- `TurnCompleted` 由 Turn 在输出交付与 `total_ms` 计算后发布，载荷为深拷贝结果；
  OutputGateway 只负责 OutputQueued / OutputDispatched / OutputSkipped / 失败补偿事实。
- 交付即最终结果，之后只能补偿；输出完成并发送 TurnSettled 后，准入账本才放行
  下一张票。

### 6.7 单角色与多角色职责总览

| 范围 | 拥有的功能 | 主要文件 |
|---|---|---|
| SingleRuntime 单角色机制 | 入站适配、Effect 唯一投递、角色开关、准入账本、调度、Turn 生命周期、原子提交、输出补偿、只读查询 | `conversation/runtime/runtime.py`、`role_runtime.py`、`turn.py`、`output.py`、`views.py` |
| Scheduler 与调度策略 | FIFO + N 槽、ORDER/READY 组合、优先级/aging、因果依赖、环检测、全局单飞 | `conversation/scheduler/`（scheduler/rules + causal/priority/serial） |
| Role 与 Agent | 角色卡/历史/原子补丁、上下文、provider、工具循环、ResponseParser、ResultRouter | `conversation/role/`、`conversation/types.py` |
| MeetingRuntime 多角色会话 | session 身份与成员预约、私有完全图、floor/eligibility/termination、结构化 Act、audience/visibility、取消/超时、成员加入退出、快照与会议事件 | `conversation/meeting/` |
| 对话层不拥有 | 世界真相、UI、存档格式、剧情分支、自然语言理解策略、共同认知算法、持久化/回放、私有任务真正并行 | 外层 adapter / host / 插件 / 未来经批准的核心演进 |

单角色与多角色共享同一套 Effect、RoleRuntime、Scheduler、Turn 与输出机制；MeetingRuntime
只增加会话编排，不修改单票单回合不变量。会话相关稳定合同留在 meeting 包内，核心
`conversation/types.py` 不理解 meeting_id、floor 或 transcript。

### 6.8 耐久、实时上下文与幂等

- **Terminal 事实**：每个叫号后的 Turn 在提交前最多产生一条 `turn_aborted`，
  正常完成产生 `turn_completed`；提交后失败只发 `CompensationNeeded`，不伪造终态。
  外层取消也会收口到同一终态路径。`turn_completed` / `turn_aborted` 只写回合围栏
  （`steps_committed`、最终 `knowledge_upto`、中止原因等），不复述 step 结果；
  step 事实由 `step_prepared` / `role_patch_committed` / `step_partial` /
  `turn_usage` / `output_*` 等记录承载。事件与返回值仍保留完整上下文块。
- **主动关闭**：`SingleRuntime.abort_turn` / `Pipeline.abort_turn` /
  `GameSession.abort_turn` 只处理排队票与活跃 Turn，返回
  `TurnAbortOutcome`（aborted/compensated/no_turn/timeout）；pending 保留给下一回合。
- **模型与处理预算分离**：`llm_timeout_seconds` 只约束单次模型请求，超时在
  agent loop 内转为 `provider_timeout` 降级；`processing_timeout_seconds` 约束
  Turn 内非模型阶段的累计系统处理时间（BUILD/PARSE/COMMIT/DELIVER/收尾），
  监听器按 phase 暂停模型等待，超时以 `processing_timeout` 中止并保留已提交
  step 的补偿。终态记录落地后不再转中止。工具调用保留各自超时。
- **启动对账**：首次 `open_role` 前读取每角色最新 `turn_ledger_snapshot` 并用
  `project_turn_ledger` 只折叠检查点之后的记录；对账由一把锁保护，并发首次
  `open_role` 共享同一次对账，不重复上报恢复事实。不完整的提交前 Turn 默认修复
  终态并重开（新 `turn_id`，`origin_turn_id` 指回旧 Turn），提交后 Turn 只修复并发
  补偿，绝不重放输出。pending 批次由 `activation_pending`/`activation_pending_cleared`
  记录恢复；必跑 pending 即使被悬空回合/排队票抑制也照常报告，并在重开票之后
  经 `restore_pending` 重新登记，由重开回合 settle 后放行；没有悬空回合的孤儿
  pending 只登记、不自动出票，等下一条输入或宿主显式处理；终态快照携带未结算
  pending，全量兜底重放的水位窗口不会排除它。已撤票由 `ticket_canceled` 阻止误重开。
  `turn_recovered` 同时记录 trigger/observation_seq/required/preempt；修复后重开先写成
  持久化意图，重启后即使没有悬空 Turn 也会继续发票，`origin_turn_id` 命中重开票后
  消费该意图。`turn_recovered`/`TurnRecovered` 同时报告 `steps_committed`，有已提交
  step 的未完成 Turn 不重放、只修复补偿。重开票在 meta 携带 `restart_attempts`，
  达到 `recovery_restart_limit`（默认 3）后只修复不重开，事件与记录带
  `restart_exhausted`。未落地动作由
  `fold_action_outbox` + `outbox_actions` 进入 `recovery_report.actions`，宿主用
  `resolve_action` 标记处理后不再报告。上层可通过 `build_game_session(recovery_policy=...)` /
  `Pipeline(recovery_policy=...)` 改变默认，报告见 `recovery_report` 与
  `TurnRecovered` 事件。
- **实时上下文**：每个 step 请求前都从活视图重建基础上下文（历史、卡/配置、
  GameView），并把当前 transcript（尚未落历史的工具交换）追加在后；step 提交
  成功后已写入历史的 transcript 尾段会被丢弃，下一请求只从历史读取已提交的
  工具结果，避免同一结果同时出现在历史与 transcript。step 提交后若外部版本
  变化且未超过 `ContextPolicy.max_refresh_rounds`，再生成一个新 step，不替换
  已提交 step。每步流式前缀独立，outbound 只交付本步未流出的部分。
- **step 提交**：每步先过 precommit、原子应用 RolePatch、写
  `role_patch_committed(step=i)`，再交付本步 say/actions/effects，最后执行
  tool_calls。`role_patch_committed` 的 step 计数进入恢复账本；`turn_aborted`
  记录 `steps_committed`，有已提交 step 的未完成 Turn 默认只 repair/补偿。
  部分 step（stale/precommit 拒绝/中断）只保留已说台词，不执行写命令。
- **工具与自身动作落历史**：工具结果在提交前只活在 transcript；Turn 通过
  `record_tool_exchange` 缓冲，在下一步提交前与回合收尾/中断时把工具交换作为
  `tool_result` 历史条目落盘（按 step 交错在台词之间），跨回合不再失忆，中断时随
  不完整回合保留。历史提交失败时缓冲不清空，回合收尾会再次尝试；只读工具无世界
  副作用，进程崩溃丢失后由重开回合重新执行。每次 step 提交成功后，agent loop 丢弃
  已随该 step 落历史的 transcript 尾段，避免下一请求从历史与 transcript 各读一份。
  本步实际执行的动作（非 Say）与受理的效果同样写 `relation=self` 的 `action`
  自身观察，角色下一回合记得自己做过什么；台词仍由路由写入。
- **逐 step 指标与用量**：每个模型响应产生 `StepMetrics`（usage/model/请求与解析
  耗时）进入该 step 的 `StepResult.metrics`；`turn_usage` 按 `step` 逐条落账，
  step 0 同时计一次 turns，因此中止回合中已提交的 step 用量仍可审计。会议转录
  也以 step 为 act 单位；纯工具步不产生“沉默”act。Studio 的 `snapshot().steps`
  以 `role_patch_committed` 为锚点折叠 per-step 记录，台词与动作/效果计数取自
  `msg_append` 的实际提交与自身观察，`step_prepared` 只提供指标与台词兜底。
- **pending 合并**：唯一 pending 槽保存多个触发与多个调用方回执；软意图只要被
  刚结束的 Turn 看到（`observation_seq <= knowledge_upto`）就视为已使用，回执落
  当前结果并合并；硬意图不受水位影响，必须再跑。未看过的软意图用 `recheck=True`
  的 `ActivationContext` 让角色策略二次判断（可决定不开口）。合批时定向受众取
  交集、任一方匿名即匿名；`max_depth` 取最小，`speech_activation` 按
  NEVER > FORCE > AUTO 合并；恢复票据携带合并后的 meta。
- **工作需求**：`Effect.activation` 只回答 never/auto/force；`auto` 忙时是软待定，
  `force` 是必做，`force.preempt=True` 才在提交点前中止当前 Turn。`direct_event`
  默认 FORCE 且不抢占；`ambient` 的 urgent 只表示策略应接受，不代替发送方承诺必做。
- **Store 利用**：默认持久化使用 `SqliteRecordStore`（WAL + `synchronous=NORMAL`，
  单事务提交，Studio 存档为 `records.sqlite3`）；JSONL 保留测试/轻量后端，并通过
  独立提交标记日志保证批量追加全有或全无：先 fsync 记录文件，再追加并 fsync
  标记；崩溃后按最后完整标记回卷未确认尾部。JSONL 仍是一次性缓存与文件签名
  检测，无换行半行在加载时截断；`.idx` 偏移索引记录每条记录的 offset/size/kind，
  `read(after_seq>0)` 只从对应字节位置向后解析，`read(kind=...)` 只解析命中行；
  索引可重建，追加索引只 flush 不 fsync。运行时在 `recovery_cache_path` 上维护
  派生启动缓存（每角色账本、幂等/用量账本、未落地动作/效果、水位与水位记录
  指纹）：启动只重放水位之后的尾部；缓存缺失、损坏、水位超前或指纹不符时整体
  回退全量重放，干净关闭时把缓存推进到末端。`RoleStore` 使用增量检查点日志：
  基帧保存完整 card/config/history，后续帧只追加新增历史，帧间链式摘要校验；
  日志相对基帧翻倍或达到帧数上限时压缩为新基帧。重开角色从检查点日志 + 尾部
  记录重放；日志缺失、损坏、水位或锚点不符时整体回退全量重放；检查点不写权威
  记录流，也不出现在 `records()` 中。`async_checkpoints=True` 把检查点规划与
  写入交给单 worker 线程池；关闭时 `flush_checkpoints`/`close_checkpoints`
  保证后写先落地，强制检查点会先 flush 再同步写。权威记录追加仍是同步提交，
  `StoreProtocol` 语义不变；SQLite WAL 已消除每次追加的显式 fsync 成本。
  检查点与恢复缓存使用紧凑 JSON（无缩进），读取端只依赖 JSON 结构。SQLite
  WAL 在 `synchronous=NORMAL` 下保证批次原子与进程崩溃恢复，掉电可能丢失最新
  一个事务但不会留下前缀；需要强掉电耐久时构造 `SqliteRecordStore(...,
  synchronous="FULL")`。
- **幂等与投递**：`Effect.idempotency_key` 是合同字段；外部输入的重复键在写
  `input_received`、过入站闸门之前检查，投递期间同键请求被拒为
  `duplicate_inflight`；已进入 intent 但无 receipt 的重复键返回
  `accepted=False/reason=duplicate_interrupted`，不再伪装成功。去重账本有界
  （默认 10000 键，记录流仍保留审计），启动时按序折叠 `input_received`
  （received）、`effect_intent`（intent）、`effect_receipt`（receipt）恢复，
  因此崩溃在 intent 之前的输入重启后同键仍被拒绝。`effect_intent` 携带完整
  effect 载荷，`IncompleteEffect.effect` 据此重建供宿主判断重放。动作执行前写
  `action_intent`，执行后写 `action_result`，动作 id 形如
  `turn_id:step:N:action:index` 并进入 `ActionContext` 与 `ActionExecuted`。
  节点内部 effect 走 `send_effect`：成功无回执，失败才返回回执，目标受不受理/
  是否开工不是投递失败。启动对账把 intent 无 result 的动作放进
  `recovery_report.actions` 并发 `ActionRecoveryNeeded`，把 intent 无 receipt
  的效果放进 `recovery_report.effects` 并发 `EffectRecoveryNeeded`；
  `resolve_action`/`resolve_effect` 可登记处理结果。核心不自动重放动作或效果；
  宿主可用 `pipeline/recovery.py` 的 `ActionRecoveryCoordinator` 按策略重放动作
  或标记 interrupted。
- **实时卡与工具策略**：`update_card` 在活跃 Turn 内立即生效，下一次请求看到新卡。
  工具声明（schema）每次请求实时读活配置，白名单逐调用实时校验；数值预算
  （max_rounds/单批上限/超时）在单轮工具循环内稳定，刷新轮重新读取。
  上下文版本只由 `(last_seq, game_view_revision)` 构成；旧的 `card_version`
  计数与 `_deferred_card_updates` 均已删除（纯卡更新不再单独触发刷新 step，
  新卡在下一步/下一回合自然读到）。
- **预算与压缩**：`ContextPolicy.max_prompt_tokens` 可选；超过
  `compact_trigger`（默认 0.82）时按 token 预算压缩历史，压缩目标落在
  trigger 以下，保留最近完整轮且永远保留最新轮。可注入
  `LLMSummaryCompactor`：更早轮次压成 user 背景摘要，缓存按逐条消息 digest
  记录已并入内容，历史窗口滑动时按"缓存后缀 == 新前缀"的最长重叠复用旧摘要、
  只增量摘要新增消息（滑出窗口的事实保留在摘要正文里）；摘要失败、为空、截断
  或超预算时回退整轮截断；`summary_min_new_messages` / `summary_min_new_chars`
  可要求新增内容达到阈值才摘要，未达到时回退整轮截断；核心不自动安装该策略。
  `HeuristicTokenCounter` 在 `role/types.py`，可按角色注入替身；
  工具落盘预览按 token 截断。未设置 token 预算时沿用字符策略：同样保底最新轮，
  压缩器失败时回退整轮截断而非硬中止；`LLMSummaryCompactor` 在纯字符预算下
  委托字符策略。
- **用量账本**：每回合写 `turn_usage`（prompt/completion/total/cache/model/
  cost/trace/raw），重启时从记录与启动缓存恢复；`usage_snapshot()` 返回
  turns/roles/session 三层合计、缓存命中率与 cost。cost 只来自 provider 自身
  字段或注入的 `usage_pricer`；`trace_records(trace_id)` 按 trace 查询整条链。
  `TurnResult.metrics.prompt_tokens` 同时给出当轮估算。
- **工具结果落盘**：`limit_tool_exchange`/`install_tool_limits` 支持
  `spill_dir`、`spill_threshold_tokens`、`preview_tokens`；超阈值写文件并只
  回填预览与路径，落盘预览只受 `preview_tokens` 约束（不叠加常规字节/行上限），
  写失败回退字节/行截断。
- **会议恢复**：`turn_started.meta` 持久化 `meeting_id`；带会议标记的悬空 Turn
  只修复并发 `CompensationNeeded(kind="meeting_interrupted")`，不会被启动对账
  误重开成普通单角色回合。`MeetingRuntime` 在回合对账后补一轮会议级对账：
  `meeting_opened - meeting_finished - meeting_recovered` 的会议写
  `meeting_recovered` 并只补偿一次；已有悬空回合的会议不重复上报。并发首次
  `open_role` 会在独立会议对账锁内复查标记，不会重复写 `meeting_recovered`
  或重复发补偿事件。
- **世界视图过期**：`GameView.revision` 在每次构建时记录；提交前与当前 revision
  比对，不一致以 `stale_game_view` 中止，不再提交基于过期世界的回合。
- **崩溃验证**：`tests/functional/test_crash_recovery.py` 用真实子进程在模型请求
  （提交前）、提交后 effect 发送前、动作分发中、效果处理器阻塞中、恢复事件处理
  中五个窗口 kill，验证修复、重开、只补偿、发送未落地与恢复事实不重复上报；
  恢复中再崩后，已记录的重开意图会在下一次启动继续执行。
- **观测**：`SingleRuntime.snapshot()` 额外暴露 `recovery`（缓存开关、水位、
  未完成 Turn/动作数）、`usage` 合计和 scheduler 的队列上限/丢弃计数，Studio 与
  自定义面板可直接读取；trace 通过记录字段查询，不在日志中输出敏感内容。

### 6.9 记录配对规范

Store 本体永远只认识 `seq/kind/data`，不解释内容；**约束落在各域的“编码门面 ↔
投影”配对上**，与 history 的渲染注册表同构。`conversation/role/store/record_contract.py`
是全部 kind 的唯一契约清单，每个 kind 登记四件事：域归属、用途分类、写入口、
读取方。`RecordCategory`/`RecordKindSpec` 两个合同类型定义在 `role/types.py`
（与 `Record` 同处），record_contract 只负责登记与查询。用途分三类：

| 分类 | 含义 | 约束 |
|---|---|---|
| `STATE` | 参与内部状态恢复 | 必须有配对投影；写入的恢复相关字段必须被读取（往返一致） |
| `AUDIT` | 观测事实 | 只由事件窗口 / `trace_records` / 域审计查询泛读；**不得被恢复投影消费** |
| `DERIVED` | 派生侧车 / 启动缓存 | 可由记录流重建，非权威，缺失即回退全量重放 |

各域配对现状（写 → 读）：

- **role**：`RoleStore` 编码 `role_opened/role_snapshot/msg_append` ↔
  `_Projection` 重放；`role_update` 是 AUDIT；
  `role_checkpoint` 是 DERIVED 检查点日志（伪 kind：写文件不入记录流）。
- **runtime**：`turn_ticket/turn_started/role_patch_committed/
  turn_completed/turn_aborted/turn_recovered/activation_pending/
  activation_pending_cleared/ticket_canceled` ↔ `project_turn_ledger`；
  `effect_intent/effect_receipt` ↔ `fold_effect_outbox` + `_load_delivery_ledger`；
  `input_received` ↔ `_load_delivery_ledger`（幂等）；`turn_usage` ↔
  `_load_usage_ledger`；`turn_ledger_snapshot` 是 DERIVED。
  `activation_decided/turn_built/step_prepared/step_partial/effect_sent/effect_result/
  effect_dropped/input_dropped/output_*/runtime_error` 都是 AUDIT。
- **outbound**：`action_intent/action_result` ↔ `fold_action_outbox`。
- **agent**：`model_request/model_response/model_error/model_partial/
  tool_call/tool_result` 全是 AUDIT；回合 transcript 由历史条目重建，不靠这些记录。
- **meeting**：`MeetingRecorder` 编码 `meeting_opened/member/edge/act/
  finished/recovered` ↔ `rebuild` + `unfinished_meetings`（含 `priority`）。
  `meeting_finished` 携带最终 `round_no`（空轮不产生 Act，从 Act 推导会少计）；
  `rebuild` 折叠 `meeting_recovered`，被对账补偿的悬空会议重放为 `interrupted`。
- **studio**：`submission_started/completed`、`studio_reveal`、`studio_change` ↔
  `StudioRecorder.rebuild` + `FactLedger` + 快照变化面板。

**有意为之的边界**（不是漏洞，写读不强制一一对应）：

- `activation_pending` 只存最后一个 `trigger`：活体 settle 也只重放最后一个
  触发，其余合并触发的观察已在历史里；`required` 单独保存（批次可能由 AUTO
  触发合并出硬意图，不能只看 trigger 的 activation），`enqueued_at` 是进程内
  单调钟，跨重启不恢复（aging 重新计时）。旧记录流不迁移；recovery cache 版本
  bump 会使旧派生缓存失效。
- 定向受众 `ChannelRouting._directed` 是瞬时会话状态，按 `turn_id` 键控；
  重开是新 turn，由宿主重新 `direct_speech` 标记，核心不持久化。
- 图拓扑 / 通道权限由游戏权威经 `ChannelPlan` 重建，不进记录流。
- 会议 floor（current_speaker/attempted/requested）不恢复，悬空会议只补偿。

**契约测试**（`tests/functional/test_contracts.py` 的 `RecordContractTest`）守护：
注册表自洽；AST 扫描生产代码写出的每个 kind 都已登记；恢复投影不消费任何
AUDIT kind；effect/action outbox、turn 账本与 pending 的写读往返。新增 kind
必须先在 `record_contract.py` 登记写入口与读取方，再写编码与投影。

## 7. Role 域

```text
RoleManager（唯一跨层门面） 目录 / 生命周期 / apply / run_turn
RoleStore（角色仓储）       role_opened/role_snapshot/msg_append 编码与重放
                           + 派生 role_checkpoint 快进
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
  `MemoryRecordStore`、提交标记 JSONL `JsonRecordStore` 与 SQLite WAL
  `SqliteRecordStore`；所有记录立即提交，关闭角色不 flush。SQLite 的
  `append_many` 在同一事务中提交，JSONL 用标记日志确认批次边界，两者都不会
  留下可读的批次前缀。它是横切持久化设施而非 role 专属功能：因 role 是最内层
  消费者而 hosted 在 role 合同，conversation/pipeline 等上层可直接 import
  （上层→下层）。组合根（pipeline）创建唯一实例并注入 role/runtime/meeting，
  全局 seq 使一条流即可全量回放。
- **存储模型：写窄口追加，读分层投影**。各域拥有自己的编码门面，只写自己的 kinds：
  `RoleStore`（role_*）、runtime（turn_*/effect_*/input_*/output_*）、`MeetingRecorder`
  （meeting_*）。写是追加、立即提交、不跨域写；读不对称——组合根/审计读全量做存档回放，
  域门面按 identity+kind 投影（`RoleStore.records(role_id)`、`MeetingRecorder.rebuild(meeting_id)`），
  角色只见自己的历史投影，永不接触原始流；插件经 `PluginRecords` 窄口（append+read，无管理操作）。
  `RoleStore` 在共享流上拥有角色记录的编码、首次打开、重放与历史重建，返回 `RoleState`，不持有活 `Role`。
- 角色记录固定形状：`role_opened/role_snapshot` 保存 card 与开放 configs，
  `msg_append` 保存历史追加，`role_update` 仅用于审计；重放不执行更新 handler。
  history 的 `seq` 直接取对应 `msg_append` 的全局记录序号，允许空洞。
  历史只追加，运行期临时历史编辑不写 Store；重建按记录流重放，未记录的
  临时修改自然丢失。
- `Turn` 在 BUILD 通过 `RoleManager.view(role_id).last_seq` 记录 `knowledge_upto`；它等于已见
  历史条目的最大 store seq，且包含已删除条目，不会因投影裁剪回退。本回合新写入的
  历史条目 seq 在这之后，因此“本回合实际看到哪一步”可审计。`speech_count` 只数自己发言。
- 当前触发观察由 `AdmissionTicket.observation_seq` 标识；BUILD 时构建器用只读包装
  在 history_snapshot 中排除它，尾部 trigger 只呈现一次。
- Runtime/Agent 在权威点追加 `input_received/input_dropped/turn_*/model_*/tool_*/
  effect_*/action_result/output_*/runtime_error` 等真正发生的行为记录；EventStream
  只负责实时通知，不自动落盘。Store 只保存后续需要的行为事实；诊断性日志保留在
  运行时/插件边界，不作为持久审计数据。
- 上下文来源定义与管理在 `context/sources.py`，消息格式化在 `context/render.py`：
  系统指令 / 世界观 / 角色卡 / 秘密 / 静态目标 / 已渲染历史 / 游戏视图；来源类只提取
  数据并委托渲染函数。历史条目在写入时已由 `role/history.py` 决定 lane/text/trust，
  `context/render.py` 只做 lane→Message 与信任边界组装。
  `context/builder.py` 只负责组装，trigger 包装在 `context/trigger.py`，显式压缩在
  `context/compaction/`。
- `GameView(role_id, data)` 定义在 `conversation/types.py`，是游戏为单个角色构造的
  当前已知快照；runtime 把 `data` 投影到 `trigger["game_view"]`，contributor 只读
  trigger，不再通过单独参数接收 GameView。游戏负责可见性过滤，核心不解释 data。
- `Redactor` 在 `studio/redaction.py`：按敏感字段与已知秘密值生成 Studio 外显脱敏投影。
  Studio 的 `events`/`snapshot` 使用它；权威记录流和 `export_state` 保留原始事实，
  供恢复/存档，不外显给 UI。
- `provider/`：`openai.py`（OpenAI 形式调用，含流式增量与工具参数拼接）、
  `retry.py`（错误分类、可回退判定与退避；上下文超长时裁剪请求副本重试一次；
  流式开始后不重试）、
  `model_routing.py`（按模型名切换 provider，内层无流时退化为完整块）、
  `capabilities.py`（无工具能力的工具历史降级、上下文窗口裁剪）、
  `fallback.py`（显式模型优先的 provider 回退链）。测试用 MockProvider 位于
  `tests/support/mock_provider.py`，不属于框架。完整 provider 必须返回 LLMResponse，
  非法返回按模型调用失败降级；请求/响应同时写入记录，流式增量只投影不落记录。
- `Role.apply_patch(patch, writer=...)` 是单角色唯一提交实现：先按
  `RoleWritePolicy` 校验写入来源与字段路径，再校验字段级 RoleUpdate 与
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
  `examples/lorebook/`，是可宿主装配的外部示例插件：BM25 索引、VOLATILE
  contributor、`recall` 只读工具、audience/secret 过滤与回合预算都在包内；
  角色 `configs.tool.allowed` 需包含 `recall` 才会把工具 schema 发给模型。
  同包还提供 World Info v2 条目激活（sticky/cooldown/delay/预算/递归）与
  V2 角色卡导入（`world_info.py` / `tavern.py`）；`examples/text_rules/` 用
  inbound/precommit/role hook 演示 input/output/prompt 正则与宏替换。
  正式游戏仍通过 `Pipeline.register_context_source` 或 role hooks 显式注入。

## 8. 插件层

### 8.1 三层入口

| 入口 | 位置 | 能改什么 |
|---|---|---|
| 接口层 API | `interfaces/api.py` | 入站 middleware/gate、出站动作闸门、只读事件订阅 |
| 表层 PluginAPI | `conversation/plugins/api.py` | 全局/角色级激活策略、调度 ORDER+READY、提交前、路由、effect、工具/动作注册与只读视图 |
| 角色钩子 API | `conversation/role/hooks/api.py` | 六个固定相位：带 RoleHookContext 的上下文/LLM 请求参数/parse/tool/tool-loop 钩子；长期 contributor 由 Pipeline 装配，parser/router 由装配期注入 |

组/区域索引进 `inbound/groups.py`，不是插件；接口实现只 import 合同模块。
`pipeline/loader.py` 支持可选 `PLUGIN_MANIFEST`（name/version/kind/requires_host/
requires_python）、禁用集合持久化、`set_enabled` 启停与 `reload` 热重载；无
manifest 的插件仍按路径名与 `PLUGIN_KIND` 加载。重载前宿主应先 `wait_idle`，让
在途 Turn 保留旧代码。

### 8.1.1 观测与用量

`usage_snapshot()` 返回 `roles` / `turns` / `session` 三层合计，包含 prompt/
completion/total、cache read/write、缓存命中率与 cost；cost 只来自 provider
自带字段或装配方注入的 `usage_pricer`，核心不内置模型价格。`trace_id` 从 Effect
的 meta 进入 TurnToken，并写入 turn/usage/action/effect 记录；`trace_records()`
可按 trace 查询整条因果链。Studio 用量面板读取同一快照；mock provider 的 usage
仅为演示估算，不代表真实模型计费。

### 8.2 接缝（S1, S3–S11）

> 接缝必须先于核心默认动作触发，插件才能拦截。

| 接缝 | 注册 API | 触发时机 | 默认 |
|---|---|---|---|
| S1 激活策略 | `register_activation_policy` / `set_role_activation_strategy` | AUTO 激活前（FORCE 跳过）；先全局硬闸门，再角色级策略 | 未覆盖角色使用默认策略；忙时 AUTO 软待定，FORCE 硬待定 |
| S3 调度排序 | `register_scheduler_order` | 派发前 ORDER | FIFO |
| S3 调度就绪 | `register_scheduler_readiness` | 派发前 READY | 全部就绪 |
| S4 effect handler | `register_effect` | receive_effect | 核心 2 kind（perceive/cancel） |
| S5 路由中间件 | `register_route_middleware` | 投递前 | 原样 |
| S6 提交事实订阅 | `on_event(RolePatchCommitted)` | 提交后 | — |
| S7 hooks | `RoleHookAPI` | 压缩后的上下文/LLM 请求参数/ResponseParser 后的响应/tool/tool-loop | 六个固定回调 |
| S8 能力注册 | `register_tool` / `register_action` | 装配 | 空 |
| S9 边变化订阅 | `on_event(EdgeChanged)` + `deliver_effect(cancel)` | 改边后 | 无 |
| S11 提交前策略 | `register_precommit_policy` | 模型生成后、写历史前 | 原样放行 |

历史渲染不是 effect/runtime 接缝，而是装配期渲染器注册：`Pipeline.register_history_renderer(event_kind, renderer, modality="*")`
（`GameSession` 同名转发）。默认件在 `conversation/role/history.py`；未知组合必走 fallback。

另外：`PluginAPI.deliver_effect(effect)` 是插件做节点间影响的统一入口；自目标
效果会被拒绝。事件回调里派生后台工作用 `deliver_effect_later` / `spawn`，任务由
PluginHost 跟踪并纳入 `wait_idle`。`spawn` 可声明 `owner`、`needs`、
`blocks_next_turn`、`cancel_on`、`background` 与 `trace_id`；blocking 任务在下一轮
prepare 前由 host 等待，background 不阻塞 `wait_idle` 但关闭时取消；
`spawn_group` 提供 allSettled/failFast。同名 tool/effect/action 注册点由首个插件
先占，后来者跳过并计入冲突诊断，内置件仍可被首个插件替换。工作元数据 `Effect.meta` /
`AdmissionTicket.meta` 是不透明袋（priority/depth/依赖/受众）。`register_effect(..., declarable=True)` 才会进入
LLM 输出 schema 与解析白名单；默认 False，核心与内部插件 kind 不可被模型声明。
可声明 effect 可附 `EffectCodec`，动作必须附 `ActionCodec`，工具可附参数 schema；
这些注册项拥有自己的字段形状，核心不再假设字符串字段。

### 8.3 默认组件

默认实现按功能归属放置，不集中在 `plugins/defaults`；只有其它人新增的实现才通过
`setup(api)` 注册。当前默认件：

| 组件 | 位置 | 关注点 |
|---|---|---|
| `default_actions` | `conversation/actions.py` | 默认动作类型 Emote/MoveTo |
| `card_updates` | `conversation/effects.py` | `update_card` 效果 → 角色域白名单更新 |
| `effect_guard` | `conversation/effects.py` | 模型 effect 的 writes 限制 + 每回合 max_effects |
| `activation` | `conversation/activation/` | 决策主流程、默认环境 / 阈值策略、角色级绑定与安装入口；忙时 AUTO 软待定，FORCE 硬待定 |
| `graph` | `conversation/graph/graph.py` | 唯一门面：拓扑、方向策略、逐边投递、可选 routing/propagation；由 Runtime 持有并安装 |
| `propagation` | `conversation/graph/propagation.py` | 生成 speech effects，并负责单条/批量分发与传播收尾（Graph 内部件） |
| `routing` | `conversation/graph/routing.py` | 通道 can_activate/visible、定向受众、私聊匿名化、改边取消（Graph 内部件） |
| `graph_scope` | `conversation/graph/subgraph.py` | 会议全连接图与定向剪边，不改全局拓扑 |
| `causal` | `conversation/scheduler/causal.py` | 因果 meta + CausalGuard 环检测 + READY/持留 |
| `priority` | `conversation/scheduler/priority.py` | 固定优先级与按请求等待时间增长的 aging |
| `serial` | `conversation/scheduler/serial.py` | SerialRule 全局单飞 |
| `history_renderers` | `conversation/role/history.py` | event_kind/modality/relation → lane/text；匿名/触觉/兜底与扩展注册 |

`conversation/plugins/` 只保留基础设施（host/api/precommit），不再存放当前项目的默认实例；
工具注册与执行逻辑统一在 `conversation/role/agent/tools.py`，插件只读投影在
`conversation/runtime/views.py`。
默认效果实现集中在 `conversation/effects.py`，其余默认件
按 runtime/graph/scheduler/actions 归位。组/区域索引在 `inbound/groups.py`；角色功能按归属
进入 `role/context/` 等能力包；`hooks/` 只保留通用注册与相位总线。
工具输出限额与工具消息回填属于 `conversation/role/agent/tools.py`。

组织原则：**正交相位 + 频率预设**；包含靠组合（activation 覆盖接收裁决，
causal-propagation = propagation + causal，serial 与 causal/priority 正交），不写单体大插件。
激活决策只给 activate 与原因，不保存触发；忙时合并产生的 pending 归
RoleRuntime，软意图在 Turn settle 时按知识水位结算，硬意图必须再跑。
`routing` 只修改/过滤沿边信息；`propagation` 只查边传递；`edges` 只增删边。
权限解析对非法布尔、写权限与配额 fail-closed；改边取消同样使用空来源内部 effect。
拓扑出边会过滤自环/未知成员并去重。传播在投递任务全部落地后才清理定向受众，
取消或关闭也会释放标记；非法/负深度停止传播。effect_guard 只约束带
origin_turn_id 的模型效果，可信游戏/插件 effect 默认 bypass。
GraphScope 只保存会议成员与剪边，不解释发言顺序。
边界示例：调度先后由 causal/priority 的基础规则或 ORDER/READY 插件负责；多角色会议
这种自定义入站事件 + 共享记录 + 业务发言顺序的流程由 `conversation/meeting/` 负责。

### 8.4 预设档位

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

## 9. meeting 与主体会话运行时

### 9.1 定位

`conversation/meeting/` 与 `conversation/runtime/` 齐平，是当前唯一的多角色会话协议包；
它不是插件，也不是通用扩展目录。简单叠加仍用 plugins；只有出现第二类完整会话协议、
且现有插件与 MeetingPolicy 无法表达时，才按框架演进新增独立主体包，不恢复
`conversation/extension/`。

- 加规则：激活闸门、调度排序、路由过滤、effect handler、工具/动作、
  上下文/记忆钩子 → plugins / role hooks。
- 加会议协议：自定义输入事件、跨回合共享记录、阻塞式协调多个角色 → `conversation/meeting/`。
- 改执行骨架：换 turn 提交/交付顺序、输出网关、调度器结构、节点外壳 → runtime 子类；
  若成为第二类完整协议，按框架演进新增主体包。
- 顺序和因果始终属于调度层：`causal` 的 `meta.depends_on` + READY/持留 + wake，
  或插件注册的 ORDER/READY；不为“内部对话有先后”新开会话包。

### 9.2 可覆盖的骨架

MeetingRuntime 通过以下 runtime 骨架替换/编排流程；这些钩子属于框架演进面，不是
插件 API。

| 骨架 | 默认 | 用途 |
|---|---|---|
| `_create_scheduler` | FIFO + N 槽 | 换队列/规则/槽位 |
| `_create_output_gateway` | 即时交付 + 补偿 | 换交付策略 |
| `_create_role_runtime` / `_role_runtime_class` | RoleRuntime | 换准入账本 |
| `RoleRuntime._create_turn` | Turn | 换叫号后的回合执行器 |
| `Turn.execute` / `_run` | 提交/交付主体 | 覆盖单回合执行顺序（稳定入口是 `execute`） |
| `_route_effect` | 路由中间件 | 权限/改写/丢弃 |
| `_decide_activation` | ActivationBindings（按 role_id 裁决） | 替换激活入口与忙时软/硬模型 |
| `_trigger_for` | RoleRuntime 内联默认 | 自定义触发载荷 |
| `_apply_effect` | 注册表分发 | 自定义 effect 语义 |
| `_after_commit` | 空 | 提交后编排（扩展钩子异常会被隔离） |

装配时由游戏/Pipeline 直接选择类：`Pipeline(..., runtime_cls=MeetingRuntime,
runtime_kwargs={"meeting_policy": policy})`，没有中央注册表。meeting 只能 import
合同模块、runtime/scheduler 基类与 graph 作用域；runtime/plugins 永不 import
meeting（架构测试守护）。不新增共享字段；会话状态用 role_id/turn_id/(source,target)
侧表，或 `meta` / `data` / `configs` 开放袋。所有写入仍走 base 命令与 effect。

### 9.3 meeting 包内容

`conversation/meeting/` 是一个完整的多角色会话协议包：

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
`wait_idle` 只观察 owner，等待者被取消不会取消会议；每个 scope
只有一个终态 task，并发 finish 共享清理与唯一 `meeting_finished`，等待者取消只
取消自己的等待。终态快照与 router 清理由事件发布前原子完成。session 路由在插件
middleware 前后各校验一次，
不可见 Act 使用空 source（管理者来源约定，避免与角色 id 碰撞），避免 payload 与
历史元数据泄漏 speaker；剪边对匿名投影同样生效，被剪方向连匿名事实也不送达。
回合中途中止/超时时，已提交 step 的 Act 仍按 audience/visibility/edge 投影给成员，
成员知识不与转录分叉。audience/visibility
既约束 runtime 投影的 Act，也约束当前话轮期间角色自发的 Effect；输出 adapter/UI
如何展示仍由外层负责，不属于对话层保证范围。

MeetingAct 同时记录 say 与 actions，action-only 回合不会再被误记为沉默；默认 floor
优先放行被其他角色点名请求的候选。活动快照包含 current speaker、act id、剩余时间、
audience/visibility 与会话边，并发布 `MeetingTurnStarted` 事实。所有对外快照与 Act
事件都使用深拷贝，调用方修改嵌套 actions 不能污染终态记录。

当前不实现“会议 Turn 与私有单角色 Turn 真正并行”；这需要改变 RoleRuntime 的
单票单回合不变量，必须另行批准。

### 9.4 新增会话协议的判断

| 场景 | 当前落点 | 说明 |
|---|---|---|
| 会议/议程/共享记录 | `conversation/meeting/` | MeetingPolicy + MeetingRuntime |
| 自定义输入协议/会话生命周期 | `conversation/meeting/` 的扩展点或 plugins | 先评估 MeetingPolicy、自定义入站与侧表 |
| 替换输出交付/调度器结构 | runtime 子类或框架演进 | 需要新的稳定骨架，不走插件 |
| 多角色原子提交/群组事务 | 框架演进，必须单独批准 | 不得绕过单票单回合不变量 |
| 自定义节点状态机 | `RoleRuntime` 子类 / `_create_role_runtime` | 不能表达为侧表 + effect 的节点行为 |

主体会话包按“一个完整会话流程”组织，不按单个类组织；一个包可以包含 DTO + 节点
子类 + 运行时子类。设计依据与候选说明见 `PLAN.md` 的边界章节。

## 10. 目录结构

```text
conversation/            对话核心
  types.py               中性数据/接缝载荷 + EventStream/EventStreamView（含 SlotState；role 不 import）
  effects.py             EffectRegistry + 通用 codec + 默认效果实现
  actions.py             Say + ActionCodec + 动作注册表 + 默认动作
  permissions.py         通道权限解析（精确/通配查找，graph/effect guard 共用）
  response_parse.py      DefaultResponseParser + DefaultResultRouter（默认解析/路由/增量投影）
  turn_events.py         观测事件 schema
  runtime/               执行机制包（实现，适配器/插件不可 import）
    runtime.py           SingleRuntime 单角色门面（event = 方法）
    role_runtime.py      准入账本（pending / PendingActivation / AdmissionTicket；SlotState 在 types.py）
    turn.py              叫号后的回合执行（Turn；ResolvedStep 在本文件）
    output.py            OutputGateway（StepOutput 在本文件；OutputSink 在 types.py）
    views.py             只读端口 + 角色/运行时投影 + PluginViews
    recovery.py          启动对账投影（turn 账本 / outbox / 幂等 / 启动缓存）
  meeting/               多角色会议协议包（与 runtime 齐平）
    __init__.py          公共导出
    meeting_types.py     请求 / act / 快照 / 事件（纯数据合同）
    meeting_policy.py    MeetingPolicy 合同 + 默认策略 + eligibility / floor 校验
    meeting_scope.py     MeetingScope + MeetingSessions + SessionBoundary（状态/索引/边界）
    meeting_record.py    Act 投影 + MeetingRecorder（事件桥 + meeting_* 持久化 + 回放）
    meeting_runtime.py   MeetingRuntime 编排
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
    history.py          历史渲染注册表 + 默认 speech/action/message 渲染器 + fallback
    types.py             共享数据合同 + HistoryObservation/HistoryEntry + RoleCard/RolePatch 命令辅助
                         + HeuristicTokenCounter / truncate_text_to_tokens（启发式 token 估算）
    agent/               role_agent.py / agent_loop.py / streaming.py / tools.py
    context/             builder.py / sources.py / render.py / trigger.py
                         compaction/（compact / strategy / validation / summarize）
    provider/            openai.py / retry.py / model_routing.py /
                         capabilities.py / fallback.py
    store/               record_store.py（MemoryRecordStore / JSONL 提交标记 / SQLite WAL）
                         role_store.py（角色记录编码 / 重放 / 增量检查点日志）
                         record_contract.py（记录配对规范：kind 分类 / 写读登记）
                         json_file.py（JSON 文件读写）
    hooks/               api.py / role_hooks.py / hook_bus.py
  plugins/
    host.py / api.py / precommit.py
    仅插件基础设施；默认实例已归位到 runtime/graph/scheduler/actions/根层

interfaces/              boundary.py / api.py / types.py
inbound/                 input_port.py / adapters.py / groups.py
outbound/                dispatcher.py / output_port.py
pipeline/                core.py / assembly.py / adapter.py / session.py / loader.py / presets.py / channels.py / recovery.py
                         api.py（宿主合同面）/ factories.py（默认实现工厂）

examples/                外部示例插件（不进入框架核心）
  lorebook/              BM25 / World Info v2 / V2 卡导入 / recall / 插件装配
  skills/                技能目录 / read_skill / allowed-tools 闸门 / 模板展开
  proposals/             proposal tools / 回合缓冲 / 最终 after_parse 合并
  text_rules/            input/output/prompt 正则与宏替换示例

studio/                  独立项目工作台
  project.py             声明式项目合同：EventSpec / SceneSpec / StageSpec / StoryTree(StoryNode/StoryEdge) / ScriptStep
  migrate.py             旧 story 列表与旧平铺 beats → 故事树/回合的一次性迁移
  workspace.py           项目工作区：目录、清单、新建、示例复制、项目复制/删除与安全解析
  assembly.py            会话装配：适配器 / provider / 上下文来源 / 通道 / 角色开放
  records.py             Studio 记录域：提交摘要、揭示与事件窗口
  ledger.py              事实台账：初始知识 + 已记录揭示的唯一投影
  engine.py              StudioRuntime：生命周期、故事树/回合游标、编辑命令与快照
  game.py                无引擎适配器：世界状态与输出实时缓存
  server.py              工作区/活动项目 HTTP API 与静态资源服务
  providers.py           mock / scripted / OpenAI 环境变量装配
  templates.py           blank / game / narrative 内置模板
  profiles.py            策略模板：speech / reactive / causal / full 预设映射
  redaction.py           Studio 外显边界的敏感字段/秘密值脱敏
  cli.py                 init / check / migrate / run / serve
  examples/              village / story（含分支）/ greyhaven / whisper / council 项目
  web/                   index.html / styles.css / js/（app、api、ui、views/）
  tests/                 118 项：项目、工作区、记录、脱敏、运行时与 HTTP 服务回归

tests/                   490 tests + 12 scenarios
  functional/            11 个归属文件：architecture / contracts / runtime / role /
                         agent / plugins / pipeline / meeting / crash_recovery /
                         skills / proposals
  scenarios/             场景脚本 + 验收断言（run_all / village / director /
                         causal_propagation / memory / meeting / meeting_lab /
                         proactive / greyhaven / greyhaven_beacon_testimony /
                         greyhaven_chain / greyhaven_save / capabilities）
  examples/              demo.py / story_demo.py / plugins/ / saves/（运行产物）
  support/               夹具与游戏侧替身：assets / game_adapters / text_game / harness /
                         fakes / roles / memory / mock_provider（测试专用示例，不属于框架）
  content/               世界与角色卡 JSON：village / greyhaven
```

框架包直接位于仓库根（没有 `npc_agent/` 外层），import 形如
`from conversation.runtime import SingleRuntime`；测试与样例一律走
`tests.*`（如 `python -m tests.examples.demo`）。

### 10.1 Studio 工作台

Studio 是框架外的独立项目工作台，不修改对话核心。它现在按“工作区 → 项目 →
设计/运行/调试”组织，不再把 demo 面板摊在一页。

**工作区与项目生命周期**

`StudioWorkspace` 管理工作区根目录（默认 `studio/projects/`，可用
`--workspace` 覆盖），每个项目是独立目录：

```text
<workspace>/<project-id>/
  project.json        声明式项目定义
  records.sqlite3     项目自己的 Studio/框架记录流
  run-state.json      故事推进游标（可重建）
```

`python -m studio serve` 打开项目首页；`python -m studio serve <项目目录|json>`
直接打开指定项目；`python -m studio init` 仍可生成模板项目。工作台可以新建项目、
打开最近项目、复制内置示例、复制项目定义（不带运行记录）与删除项目；项目卡片显示
角色/事件/场景/故事规模与 provider。项目切换会关闭旧运行时，仍有脏标记时在切换/
关闭前确认。新建/复制对话框通过 `/api/projects/preview-id` 实时显示最终目录名；
留空按名称生成，少于三个 ASCII 字符的中文名回退到 `project-YYYYMMDD` 日期目录，
冲突自动编号；显式 ID 冲突或非法时禁用提交。旧 `story` 或旧平铺 `beats`
项目在加载或工作区扫描时自动迁移一次：先写 `project.json.bak`，再原子写回
故事树 + 回合 schema；卡片和项目顶栏都会标记“旧版已迁移”，顶栏悬停可看备份路径。`serve` 不再允许端口复用，重复启动会直接
报告端口占用。首页与顶栏显示 Studio 版本、启动时间与工作区路径，便于识别旧实例。

**项目模型**

- `RoleSpec` / `ChannelSpec` / `FactSpec`：角色、通道与事实台账。
- `StageSpec`：项目级舞台布局；`background` 只接受 `#RRGGBB` 或空值，
  `StageNode(role_id, x, y)` 使用 0–100 的画布百分比坐标。缺省节点由前端按角色
  顺序自动环形排布；保存舞台不会重建会话。删除角色时同步清理它的舞台节点。
- `EventSpec`：可复用环境事件；`kind`、`text`、开放 `data`、收件人 `audience`、
  回应受众 `reply_audience`、`activation`、`whisper`、`max_depth`、
  `speech_activation`、`interrupt`、逐角色 `patch` 与 `reveals` 都是一等字段。
- `SceneSpec`：参与者 + 有序 `rounds` + 自动结束条件 `end_when`。一个回合是
  `{label, beats}`；回合内最小 `beats` 仍可单独运行、单独记录。节拍可以是
  `ScriptStep` 对话步骤、`{"verb":"environment","event_id":...}` 环境事件引用，
  或 `{"verb":"end","note":...}` 显式结束时刻。
- `SceneEndCondition(fact_id, role_id)`：回合结算后检查；角色为空表示任意持有者。
  所有条件满足时提前结束；未设置条件且回合耗尽时自然结束。
- `StoryTree(root_id, nodes, edges)`：一个项目一棵严格故事树；根到叶的路径就是
  故事线，`StoryNode` 只引用 `SceneSpec`（同一场景可出现多次），可用 `act` /
  `chapter` 标签参与故事分组（幕在外、章在内，只影响展示与导航，不影响运行顺序），
  `StoryEdge.label` 是分支名。校验要求根存在、节点/边 id 唯一、非根最多一个父节点、
  根无入边、无环、全部可达、场景引用存在；多出边时 label 非空且唯一。
- 运行游标是 `path / current_node / round_cursor / beat_cursor / awaiting_branch`：
  场景入口揭示事实；`advance_round` 执行当前回合剩余节拍并结算本轮，
  `run_story_step` 只执行一个节拍。显式结束时刻必须是最后一个回合的最后一拍；
  结束条件只在回合边界判定；单出边自动推进、多出边进入等待分支、叶子结束。
  `choose_branch` 只在等待状态有效；`seek_node(node, round, beat)` 截断路径；
  `reset_story` 回根。独立 `run_scene` / `run_scene_beat` / `run_event` 仍是预览，
  不移动游标。
- 旧 `project.story` 与旧平铺 `beats` 都不再接受；旧项目在加载时自动迁移，
  也可用 `python -m studio migrate` 手动转换。旧 `story` 事件条目生成单节拍场景，
  旧平铺节拍按“每拍一回合”迁移以保留原推进节奏。运行期只有故事树 + 回合 schema。
- `ScriptStep` 仍是高层动词：`receive/announce/tell/notify/ask/speak/say`，
  可选目标、说话者、听众、回应受众、激活、抢占、匿名、传播深度与听众反应；
  `environment` 节拍只允许 `event_id` 与 `note`；`end` 节拍只允许 `note`。
- 传播安全默认：新建事件与节拍默认 `max_depth=0`、`speech_activation=never`；
  “不限制深度”与“听众会反应”同时出现时，Studio 在应用前阻断并提示回声风险。
  场景详情提供单轮/受控 1 层/自由 3 层三个传播预设，一次应用到全场景对话节拍。

场景入口的 `reveals` 在第一个回合的第一个节拍前写入事实台账；环境事件按收件人应用
`patch`，逐角色使用独立的 `update_card` 幂等键。`GameSession.environment`
本身也支持 `reply_audience/whisper/max_depth/speech_activation/interrupt`，
Studio 不绕过 pipeline 另造一套。

**运行时与快照**

`build_assembly` 把项目、策略模板与记录流装配成 GameSession；`StudioRuntime`
负责生命周期、故事推进、编辑命令与观测快照。事实知识由 `FactLedger` 维护：
初始持有来自项目，运行期揭示写 `studio_reveal` 记录并在重启时重放，实时与
重建结果必然一致。输出动作只从 `action_result` 记录重建，适配器内存列表仅是
实时缓存；每个输出通过 `ActionExecuted` 事件补 `turn_id`/`step`，重启时从
记录里的 `action_id` 还原。所有写操作共用一把 mutation 锁，策略切换等待在途提交；
角色编辑即时写入活角色而不重建会话。项目编辑只有一种保存语义：应用修改即自动写入
`project.json`，`project_dirty` 只在写失败时出现；内置示例默认关闭自动保存，避免
直接打开示例试玩时改写仓库文件。回到开头会设置 `outputs_marker`，把已有输出转为
历史记录；快照分别报告 `本次` 与 `历史`，清空试玩才删除记录与输出。
事件/步骤/脱敏投影按记录 `latest_seq` 与项目对象缓存，追加记录或替换项目时失效。
UI 快照与事件窗口经 `Redactor` 脱敏；`export_state` 仍导出完整记录、知识台账与
故事树游标（含输出标记），供宿主持久化与恢复。
`StudioRuntime.snapshot()` 额外包含 `world`（适配器当前世界状态）、`inspection`
（`GameSession.inspect()` 的只读观察合同）与 `contexts`（每个角色最近一次
`ContextBuilt` 的进程内缓存；重启后回退到 `model_request` 记录，不做实时重建）。

**实时流转**

`StudioRuntime.live_payload()` 维护一段有界、瞬时的 live 事件流：
`started / beat_started / output / beat_finished / round_finished / idle`。
它不写入 Store，也不占 mutation 锁：`advance_round` / `run_story_step` 在持锁
执行期间发布节拍事件，`StudioAdapter.on_output` 在每次 Say/动作真正执行时补
一条 `output`（含角色、动作类型与截断文本）。`/api/events` 每帧同时检查 live
序号与非运行中的完整修订号：运行中只推 live，结束后再推 revision 触发快照
刷新；`/api/live` 提供同一份只读流。因此模型等待期间浏览器仍能收到节拍与台词，
但 live 只是展示事实，权威记录仍由正常提交写入。

**网页工作台**

前端无构建步骤，使用 ES modules（`studio/web/js/`）：

- **项目首页**：项目卡片（规模与模型）、搜索/排序、最近项目、内置示例复制、
  新建、复制与删除项目。
- **设计模式（编排）**：默认进入故事编排工作台。左侧是章 → 幕（场景）故事树，
  显示分支名、当前路径、状态与每章幕数；中央是角色与通道拓扑（SVG 连线 + 可拖拽
  节点），点击角色/连线只在右侧切换编辑对象、不改视图，拖动保存站位，并提供
  “返回当前幕”；右侧是选中幕、故事节点、角色、通道、事件或事实的完整编辑器；
  上方显示当前幕、段/拍进度、运行状态与推进按钮；
  底部是输出/事件/回合/用量坞。空白项目从零角色、零场景开始，按“角色 → 场景 →
  故事树”引导搭建；中央拓扑自带背景与自动布局工具。资源库仍保留角色、通道、
  场景库、事件、事实、世界、检查、帮助与概览；列表支持搜索，角色/事实/事件/
  场景可复制；概览可直接编辑
  provider（mock/scripted/openai）、模型、温度、能力与价格表。
- **故事层级**：章分组幕（场景），幕由有序“段”分组节拍，节拍是最小运行与记录
  单位。幕可无限长，由结束时刻、事实条件或段耗尽终止；结束原因由作者决定。
  故事树节点属性编辑场景、章、可选幕标签与备注，左侧与结算按章分组，分支即出边；
  分支子节点默认继承父节点的章/幕标签。场景编辑器用段卡片编排节拍，可增删/
  排序/复制/合并段，每个节拍仍可单独运行、单独记录。
- **scripted 与多选**：scripted 响应每行可用“角色名 | 台词”指定说话者，未标注行
  进入共享序列，多角色示例按角色独立推进脚本游标；显示名必须唯一且不能与其他
  角色 id 冲突，也可直接用角色 id 标注，冲突在装配期报错。新建角色/事实/事件/
  场景成功后选中并打开新条目；原生多选控件自动显示“按住 Ctrl / Cmd 多选”、
  已选计数与全选/清空；动词下拉与节拍行使用中文主标签，API 名作为次要信息，
  帮助页提供动词对照。删除被引用对象时先弹出可定位的引用清单；真实密钥只读
  `NPC_LLM_*` 环境变量，面板只显示是否已设置。角色/事件/世界的开放载荷、
  事件补丁与价格表都使用统一属性编辑器（对象/数组/标量逐项编辑，支持增删与
  嵌套），作者不需要书写 JSON；完整数据只在调试、实时视图与导出中只读查看。
- **世界**：初始世界状态与角色已知视图都用属性编辑器逐项编辑，支持对象/数组/
  标量、增删属性与嵌套；标题显示名称、ID 次之，可补齐缺失角色或全部置空。
  保存后同时写入运行中的适配器；只读展示当前适配器状态。角色视图的未知角色键
  在前后端都会拒绝；角色改名不改变 ID，世界页按当前名称显示同一 key。
- **项目检查**：汇总故事树为空、角色无通道、场景无段/节拍、事件无文本/未使用、
  场景未放入故事树、事实无揭示入口等断点，并可一键定位到对应编辑器；纯说话
  模板不检查通道。
- **运行模式**：首屏以当前幕/段、输出与分支为主，左侧保留同一棵故事树；完整
  故事树仍可折叠。顶栏常驻“退出”（回项目首页，有未保存修改先确认），保存/
  清空/导出/导入收在“更多”；运行模式隐藏重复的“下一步/清空试玩”，运行页只在
  “更多操作”里保留重置入口。进度条带“故事 X/Y 节点 · 当前第 N/M 段”文字；
  导演视图显示路径面包屑、当前节点、当前段节拍与分支；玩家预览只显示当前场景
  与最近对白，不显示 turn/step/输出计数等技术字段。完整故事树与结算路径沿用
  幕/章分组。导演视图在轮次摘要下方展示
  舞台画布：当前场景参与者亮起、最近发言者脉冲、出边高亮；推进过程中会显示
  live 状态条与最近台词，目标节点变为琥珀色、发言者脉冲、出边高亮；点击角色
  打开角色监控，可查看槽位/相位/本进程水位、最近上下文、历史与输出，并可跳到
  完整角色历史；重启后的水位与空上下文会明确标注为本进程状态。故事推进到叶子后，
  当前步骤位置改为结算面板：汇总本路径节点、本次输出、累计提交/变化/步骤与已确认
  事实，并保留回到开头、重跑上一拍、调试和导出入口。“推进本轮”执行当前段的
  剩余节拍并结算，“逐拍执行”只走一个最小节拍；段结算面板显示执行拍数、提交、
  输出、事实揭示、角色变化与结束原因，场景切换或故事结束后仍保留。等待分支时只
  显示分支选择；零输出节拍给出行摘要；mock/scripted provider 有常驻演示提示。
  mock 台词按角色名生成稳定变体并带角色前缀，只验证链路不验证内容。“回到开头
  （保留记录）”只移动游标并把旧输出转为历史，“清空试玩…”才删除记录、历史与
  输出；本次输出为 0 时不再展示上一轮的“最近一步”。输出按运行回合分组（Turn #N），
  场景内进度称“第 N/M 段”，避免与运行回合混淆；并区分本次与历史记录；快捷
  输入折叠在高级区。场景内可单独运行整场或单个节拍，并可明确确认后重跑上一拍
  （故事结束后的结算页也保留该入口，追加新运行回合、不改结局）
  （追加新运行回合，不回滚记录）。返回项目首页时顶栏隐藏保存/推进/试玩操作。
- **名称优先**：运行摘要、输出回合、玩家预览、故事树主行与事件流分组显示角色/
  场景/事件名称，原始 ID 只放在次行、悬停或调试视图；环境事件摘要显示事件名称。
- **调试模式**：事件流按 trace 折叠，单回合 trace 直接展示事件，多回合或无 trace
  时再按运行回合分组；分组标题只显示“角色 · 运行回合 #N”或“无 trace 事件”，
  trace 小字在次行，不再出现 `trace trace:` 前缀。可只看异常并显示异常计数，
  选中事件可跳到所属回合或请求；请求上下文（model_request 最终消息、估算 token、
  原始 JSON、复制 Prompt、跳回合）、回合步骤（指标、关联事件、跳到请求）、活动
  （slot/phase/ticket/pending 与调度队列）、拓扑（SVG 节点连线图 + 列表审计，运行中
  角色高亮）、上下文（每个角色最近一次 ContextBuilt 的块/计划，缓存缺失时回退最近
  请求）、角色变化、用量、提交和角色历史/记录流；请求视图聚焦时暂时收起右侧检查器。
- **提示与校验**：toast 统一队列、自动过期（信息 3.5s、错误 8s）、手动关闭与
  去重；切换项目/模式/视图时清空旧提示。表单校验错误显示在弹窗底部，不残留到
  其他项目；回声组合阻断等规则仍在内联提示中解释。
- **底部坞**：输出/事件/回合/用量标签，可折叠；三栏与坞各自滚动，不再整页上下滑。

路径、项目文本与角色内容一律用 `textContent` 渲染，不能插入 `innerHTML`。
工作台通过 SSE 修订推送刷新快照，EventSource 不可用或断开时回退轮询；忙碌、
编辑中或页面隐藏时跳过自动刷新。高层回执中的 `InteractionResult.changes` 写入
`studio_change` 记录，重启后仍会在“角色变化”面板显示已提交与越界拒绝字段。

本地 HTTP 服务默认绑定 `127.0.0.1`，线程只做 IO，协程统一回到一个事件循环；
请求体限制 1 MiB，静态资源只从 `studio/web/` 白名单路径读取，`message_role` /
`source_id` 在服务边界校验。该服务没有鉴权，不应直接暴露到公网；真实模型仍只
读取 `NPC_LLM_*` 环境变量。内置示例：

```bash
python -m studio serve                                   # 项目首页，默认工作区
python -m studio serve studio/examples/greyhaven.json    # 三幕调查
python -m studio serve studio/examples/whisper.json      # 叙事短篇
python -m studio serve studio/examples/council.json      # 三方议会
```

## 11. 常见扩展路径

| 想加什么 | 改哪里 |
|---|---|
| 新游戏接入 | 实现 `GameAdapter` + 可选 `AdapterLifecycle`，用 `build_game_session` 装配并通过 `GameSession` 提交 `EngineEvent` |
| 新游戏输入适配 | `inbound/` 新增适配器 → `Effect(kind="perceive")`；内容/新增变量放 data，工作参数放 meta；不动 conversation |
| 新游戏输出适配 | 实现 `GameOutputPort.execute` 并返回 `ActionResult`；需要逐字显示台词时再实现可选 `stream_say`（收到的是增量片段）。动作闸门由 outbound dispatcher 统一处理 |
| 温和接收 / 忙时需求 | 注册全局 S1 激活策略，或用 `set_role_activation_strategy` 绑定单个角色；忙时 AUTO 自动进入软待定，需要必做时发送 `activation=FORCE`；需要评分时使用 `conversation/activation/threshold.py` |
| 主动发起 | `GameSession.speak(role, note=...)`，或提交带目标文本的 perceive Effect；是否开工由 FORCE/策略决定 |
| 简单节点间交流 | `GameSession.connect` + `say/speak`；需要底层控制时用传播组件或订阅 RolePatchCommitted + `deliver_effect_later` |
| 玩家/NPC 对话、环境广播、受控传播 | `GameSession.tell/notify/ask/announce`；`max_depth` 截断链路，`speech_activation` 控制听众反应 |
| 剧情分支 / 模型结构化决策 | 注册自定义 action codec（`session.make_api().register_action`）并读 `TurnResult.executed`；示例见 `tests/examples/story_demo.py` |
| 读取模型角色变化 | `InteractionResult.changes`；越界拒绝同时发 `RoleUpdateRejected` 事件 |
| 多角色会议/议程/共享记录 | `conversation/meeting/`（MeetingRuntime + MeetingPolicy） |
| 会议私有子图/剪边 | `conversation/graph/subgraph.py` 的 `GraphScope`；全局拓扑仍走 runtime |
| 因果/先后/全局单飞 | `conversation/scheduler/causal.py` / `serial.py`；插件式注册 SchedulerReadiness + wake |
| 优先级/aging | `conversation/scheduler/priority.py`；插件式注册 SchedulerOrder |
| 定向发言/私聊 | `Pipeline.direct_speech` / `runtime.direct_speech`；visible=False 渲染为“有人” |
| 通道权限 | `ChannelPlan` + `Pipeline.update_edge` / `set_channel_permission`（撤权均触发撤票对账）；模型写权限/配额再加 `conversation/effects.py` |
| 更新角色卡 | 投递 `update_card` effect（默认组件 `conversation/effects.py`） |
| 临时上下文块 | `ContextProtocol.add_block(build, block)`；只作用于本次构建 |
| 长期上下文来源 | 开发者在 `Context` 内部实现 `ContextContributor`，通过 `Pipeline` / `GameSession.register_context_source` 装配 |
| 上下文位置/深度/可选预算 | 在 contributor 上声明 `position` / `depth` / `mandatory`；builder 生成 plan 并处理 optional 丢弃 |
| 世界书/角色卡导入 | 宿主解析后交给 `examples/lorebook` 的 `WorldInfoBook` / `import_character_card`；框架不内置导入器 |
| 文本替换/宏/正则 | 参考 `examples/text_rules`：input→inbound、output→precommit、prompt→after_context_build |
| 新模型/存储 | 实现 `ProviderProtocol` / `StoreProtocol`，由 Pipeline 注入；需要逐字台词时再实现可选 `stream` 方法；需要能力裁剪/回退时装配 `FallbackProvider` 或声明 `capabilities` |
| 自定义模型输出格式 | 实现 `ResponseParser`，通过 `Pipeline` / `build_game_session(response_parser=...)` 装配 |
| 自定义模型结果处置 | 实现 `ResultRouter`，通过 `Pipeline` / `build_game_session(result_router=...)` 装配，返回 `StepProduct` |
| 自定义工具执行 | 实现 `ToolGateway`（执行 + schema 同源），通过 `Pipeline` / `build_game_session(tool_gateway=...)` 装配 |
| 新角色状态更新 | 提交字段级 `RoleUpdate(field, value)`；`RoleWritePolicy` 按写入来源校验字段路径，模型字段可在装配期配置 |
| 新节点效果 kind | `register_effect(kind, handler, declarable=..., codec=...)`；语义与字段形状由插件解释 |
| 新调度策略 | 分别注册 scheduler ORDER 或 READY；两者可组合 |
| 提交前校验/改写 | `register_precommit_policy` 处理 `PreparedStep` |
| 输入信号变换/过滤 | `InterfaceAPI.on_inbound_middleware` + `on_event_received` |
| 新记忆/检索/摘要 | 自定义 `ContextContributor` / role hooks；宿主装配示例见 `examples/lorebook/`，框架不内置 |
| 会话协议/执行骨架替换 | 先评估 `conversation/meeting/` 的 policy 与 plugins；确需新骨架时按框架演进新增主体包，装配仍用 `Pipeline(runtime_cls=...)` |

## 12. 测试与验证

functional 测试按 `architecture / contracts / runtime / role / agent / plugins / pipeline`
七个核心归属文件组织，另有 `meeting / crash_recovery / skills / proposals` 四个专项文件；
新增测试进入对应文件，不按插件、版本或单个方法新建模块。
共享替身放进 `tests/support/`；重复案例用 `subTest` 或参数表，竞态、回滚、补偿和
关闭围栏等唯一回归保留独立方法。scenarios 继续承载完整业务路径，不拆成机制断言。

```bash
python -m tests                                        # 全部 490（functional + scenarios）
python -m unittest discover -s tests -t .              # 同上
python -m unittest discover -s tests/functional -t .   # 仅机制/功能测试
python -m unittest discover -s tests/scenarios -t .    # 仅场景验收
python -m unittest discover -s studio/tests -t .       # Studio 118 项
python -m tests.scenarios.run_all                      # 12/12
python -m tests.benchmarks.bench_records               # 10k 角色记录/检查点基准
python -m tests.examples.demo
python -m tests.examples.story_demo                     # 开发者高层动词三幕剧情
python -m tests.examples.demo --plugin tests/examples/plugins/example_hooks.py
python -m tests.examples.demo --plugin tests/examples/plugins/role_guard.py
python -m tests.examples.demo --plugin tests/examples/plugins/group_router_plugin.py
python -m tests.examples.demo --plugin tests/examples/plugins/priority_scheduler.py
python -m tests.examples.demo --provider openai
```

真实模型使用环境变量 `NPC_LLM_BASE_URL` / `NPC_LLM_API_KEY` / `NPC_LLM_MODEL`。
改动后至少跑单测 + 场景；改 import 关系必须跑
`tests/functional/test_architecture.py`。`test_studio_imports_pipeline_only` 守护
宿主只依赖 pipeline；`test_pipeline_api_uses_contracts_only` 守护公开合同面。
旧独立 RoleStore JSON 信封不再进入记录读取路径；demo 冒烟请使用新的 `--saves`
目录，避免旧运行产物干扰。

### 12.1 十二个场景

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
| `capabilities` | 技能按需正文 / proposal 最终提交 |

### 12.2 灰港五幕验收

- 主路径结果：镇子得救、守夜灯重亮、镇长认罪、塞拉斯被制服、无死亡。
- 关键分支：不救莉亚 → 格伦战死且灯不亮；弱证据 → 玩家失去公信力；
  与塞拉斯交易 → 镇子不得救；承诺破裂 → 艾琳信任下降。
- `greyhaven_chain` 的真相/位置/关系/秘密/证据/分支/离屏事件/动作输出都在游戏侧。

## 13. 边界与已知限制

### 13.1 核心不做

- 节点间传播、因果顺序、全局单飞、优先级、定向发言：由 graph/scheduler 的默认组件
  或插件组合实现。单角色单票单回合与唯一 pending 批次是核心 invariant。
- 角色给自己发 effect：核心直接拒绝；自更新走 `RoleManager` 门面。
- 记忆/信念/关系/心情/检索/摘要/规划：role hooks 与游戏侧。
- 动作/效果/角色更新的流式执行：只有 say 支持提交前增量呈现；动作与效果仍等完整
  解析和提交，不保证跨回合物理串行。
- 插件热重载/依赖管理/沙箱、多场景管理、拓扑与记忆之外的通用持久化：
  按真实需求排期。

### 13.2 诚实边界

- 已交付输出不可撤回；核心只发 `output_failed` / `close_postcommit` 补偿事实。
  tools 只读，游戏状态变更走 actions。流式台词在提交前已经到达游戏，因此完整
  结果不匹配时无法撤回；`StepOutput.say_already_streamed` 只在完整 say 与已流文本一致时去重。
  流式开始后 provider 不重试；每个 step 的 say 都是真实输出，工具轮的 say 不再
  缓冲或丢弃。precommit 看到的是本步完整结果，但无法阻止本步已经流出的前缀；
  stale/precommit 拒绝只保留已说台词，写命令不执行。后续 step 失败不回滚前一步。
- `wait_idle` 等待“无运行中 Turn、无可派发取餐票、无在途结算”；被就绪规则持留的票
  与不会自己运行的孤儿 pending 不算忙，也不等待不请求激活的 Effect handler。
- 因果依赖中止后，既有依赖工作保持持留，新依赖以 `dependency_aborted` 拒绝；宿主需
  显式取消被阻塞角色。`CausalPolicy` 的已提交 turn_id 集合仍随运行时长增长，
  长驻进程应由使用方增加保留策略。
- 卡更新作用于活角色且 id 不可变；card 与 history 都是 StoreProtocol 记录的投影。
  Turn 活跃期间外部 card/config 更新立即生效并参与下一次请求的上下文版本；
  observation 同样立即记录；history 只追加，重开或 `rebuild_history` 后回到
  记录流事实。
- 压缩只作用于本轮 prompt 的 APPEND_ONLY 历史视图；不修改 Role.history 或 Store，
  也不能删除 system、persona、SLOW/VOLATILE 上下文与 trigger。
- 节点间传播默认关闭；标准预设通过 `Graph` 的 propagation 能力沿边交流，且 effect 不能指向自己。
- `close_role` 默认先 drain 活跃 Turn（有超时兜底），再归档；全局 runtime
  close 走强制取消，避免退出无限等待。
- `TurnSettled` 之后槽位才空闲；提交后到达的激活只能成为 pending，不能并发
  开同角色第二回合。
- 普通 pending 是“软触发”：当前 Turn 已看到该观察时会被合并；需要必跑必须
  显式发送 `activation=FORCE`（进入 required 硬 pending），不能靠策略或强度。
- 会议 audience/visibility 保证覆盖 runtime 投影 Act 与当前话轮角色 Effect；输出
  adapter/UI 的展示与审计由外层负责。会议转录的记录与回放由 `MeetingRecorder` 在
  共享记录流上承担；世界存档格式、共同认知算法和自然 floor 不属于对话层。

## 14. 交接清单

### 14.1 阅读顺序

1. 本文件（现状、规则、边界）。
2. `conversation/role/types.py`（HistoryObservation/HistoryEntry 与共享合同）+ `conversation/role/history.py`（渲染注册表/默认渲染器/fallback）+ `conversation/role/protocols.py`（能力接口、内部端口与六个 hook）+ `conversation/role/services.py`（Role 写侧实现）+ `conversation/role/context/compaction/compact.py`（压缩定义与主流程）+ `conversation/role/store/record_store.py` + `conversation/types.py`（含 EventStream 与 GameView）+ `effects.py` + `role/agent/tools.py`。
3. `PLAN.md`（设计依据、主体会话与扩展判断、路线）。
4. `conversation/role/manager.py`（唯一门面与 role_factory）、`conversation/role/role.py`（状态、写入口与回合执行委托）、`conversation/role/services.py`（写事务与历史投影）、`conversation/role/types.py`（RoleUpdate/RolePatch 校验与命令构造）。
5. `conversation/runtime/runtime.py`（SingleRuntime 单角色门面）与 `runtime/views.py`（插件只读投影）。
6. `conversation/runtime/role_runtime.py`（准入账本：pending / ticket / settle）。
7. `conversation/runtime/turn.py`（叫号后的执行、提交、交付与 settle）。
8. `conversation/activation/`、`conversation/graph/graph.py`（Graph 门面）与 graph 内部件、`conversation/graph/subgraph.py`、`conversation/scheduler/causal.py` / `priority.py`（默认件与多角色能力落位）。
9. `conversation/meeting/`（多角色会话协议与 MeetingRuntime）。
10. `tests/scenarios/greyhaven_chain.py`（五幕游戏导演）。

### 14.2 动手前检查

- 先跑 `python -m tests` 与 `python -m tests.scenarios.run_all` 确认基线。
- 任何 import 关系调整后跑 `tests/functional/test_architecture.py`。
- 游戏与 Studio 只 import `pipeline` SDK；不直接 import conversation/inbound/
  outbound/interfaces。插件作者仍可用 conversation 合同模块；pipeline 永不
  import studio。新宿主能力进 `pipeline/api.py` 或 `pipeline/factories.py`，
  不要让宿主绕过 SDK 直连实现。
- `pipeline/factories.py` 是唯一允许 import `conversation.role.context` 默认实现
  的 pipeline 文件；其他 pipeline 模块只依赖合同。`pipeline/api.py` 只做 re-export，
  不复制类型。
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
  不是第二份权威存储；历史只追加，重放不执行更新 handler。
  写事务与历史投影实现放在 `services.py`，Role 保留公共薄入口，不把
  RoleCommit/RoleHistoryService 加成第二层门面。RoleStore.load 返回 RoleState，
  RoleStore.save 接收 card/configs 与待提交历史并返回实际序号，不直接修改活 Role；
  加载/重放与提交仍分别归 RoleStore 和 Role 事务。
  覆盖类能力（context+compaction、provider、records、hooks、events、schema、
  tools、parser/router）由装配方直接注入 Role；Role 只依赖合同与内部 RoleAgent，
  不 import context/provider/store 的具体实现。
- 模型、插件、宿主与内部写入都必须经过 `RoleWritePolicy`：模型输出在进入
  ResultRouter 前过滤，其余来源在 `Role.apply_patch` 提交点校验。新增可写字段
  时扩展策略路径，不把结构化信息塞进 `card.data` 绕过边界。
- 可替换实现只通过窄接口接入：`role/protocols.py` 的 `StoreProtocol`
  （append/append_many/read）、`ContextProtocol`、`ProviderProtocol`、
  `ResponseParser`/`ResultRouter`、`ToolGateway`（执行与 schema 同源）；
  parser/router 由装配期注入，不进入 RoleHookAPI。`RoleAgent`/`AgentLoop` 是固定框架，
  hooks 只做相位插入，不开放整块替换。
- `Role.card` 返回深拷贝，`ContextRolePort` 不暴露 tool_policy；同一轮所有
  contributor 共享一份只读 trigger 快照，event 观察者仍按人复制，保持外部
  观察隔离。`RoleUpdate` 是字段级修改；`Role.apply_patch` 必须拒绝重入，并在 records append
  失败时回滚 card/config/history/高水位。history 临时编辑必须允许从 Store 重建，
  不得写回记录流。
- StoreProtocol 只认识 seq/kind/data；不要在 Store 内引入角色、受众、分支或记录分类。
  history、Studio 与插件都是 records 的投影，按 watermark 惰性重建；测试用
  MemoryStore 也只是测试示例自己的存档，不属于框架核心。
  长驻持久化默认 `SqliteRecordStore`（WAL、单事务批次、Studio `records.sqlite3`）；
  JSONL 保留测试/轻量后端。任何后端的 `append_many` 都必须保持整批原子，不能把
  可读前缀当作已提交记录；SQLite/JSONL 都由单进程持有，跨进程共享不在保证范围。
- 上下文层是稳定性契约：STATIC/SLOW 用 system，APPEND_ONLY 用 user/assistant，
  VOLATILE 默认 system，TRIGGER 的尾部呈现仍由投递方 `message_role` 决定（user/system），
  但 HistoryEntry 的 lane 在写入时由 HistoryObservation 渲染决定。
  同层来源先按 `ContextPolicy.source_order`，
  再按显式 `order` 排序；未声明 order 的来源默认放该层最后。每轮变化的内容不得
  放到 APPEND_ONLY 前面。
- 压缩只能拿到唯一 APPEND_ONLY 历史块，不能看到或删除 system/persona/trigger；
  历史编辑是投影级操作，重开或 `rebuild_history` 会回到 Store 事实。
- 不把记忆/因果/传播/卡更新等语义塞回核心；走接缝与插件。历史渲染器通过
  `Pipeline.register_history_renderer` 扩展，未知 event_kind/modality 必须走 fallback，
  不得丢弃历史。
- History 在写入时渲染并只保存一条视角条目；Context 不再重新解释 `dialogue/
  observation` 或根据 source 猜 user/system。新增感官用 modality + renderer，
  不要往 event_kind 里堆“听觉/视觉”。
- 核心 effect kind 只保留 perceive/cancel；内容分类与激活原因不进入核心。
  原因写入开放 data，呈现方式只由外部提供 `message_role`；不要恢复 intent、
  initiate 门面或 activate kind。
- Role 不推断 trigger 的信息类别：trigger 文本由投递方写好，Role 只按 `message_role`
  渲染尾部 user/system。历史条目必须在写入时由 HistoryObservation 的
  event_kind/modality/relation 渲染出 lane/text，context 不再按 kind/source 猜测。AUTO 紧急度只读取开放的 `urgent`/`salience` 等策略字段。
- 记住准入与执行的分界：Ticket 在 RoleRuntime，叫号后的 phase/提交/交付/settle
  在 Turn；不要把它们合并成一个自由修改状态的类。
- 发票后入队前的取消窗口必须由 RoleRuntime 取消标记覆盖；换票期间暂停 pending
  放行，旧票落地后再结算新意图，不能只依赖 scheduler.cancel_queued。活跃 Turn
  被 `preempt=True` 中止时先自然收尾，不能直接递增 generation 丢掉已完成结果；
  提交点后的抢占只报告 `CancelTooLate`，不伪装成已打断。
- 角色来源的 effect 只能发给其他角色；外部/管理者来源使用空 source。自目标在投递入口拒绝。内部 cancel 使用空
  source + `meta.runtime_internal=True`，不能占用可能与角色重名的 source 字符串。
  Turn 内 effect 只 send，不等待目标回合。
- 激活策略只能返回 `ActivationDecision(activate, reason)`；不要恢复强度枚举、
  数值阈值或 bool/None 兼容。默认策略绑定所有未覆盖
  角色，角色级策略只覆盖目标角色；`register_activation_policy` 只作为全局硬闸门，
  不能替代默认/角色策略的绑定职责。`Effect.activation` 仍是没有 None 的三态输入，
  默认 NEVER；`preempt` 只允许与 FORCE 搭配；handler 只返回 `request_work` 布尔。
- pending 只能由 RoleRuntime 持有；激活策略只返回 `ActivationDecision`，不得私藏工作项。
- 插件注册的 effect 默认仅供内部使用；只有显式 `declarable=True` 才进入 LLM
  输出 schema。
- meeting 只增自己的文件、不改 runtime/graph/role；可用 graph 的 `GraphScope`，需要新骨架钩子时按框架演进处理。
- causal/priority 的基础规则与插件 ORDER/READY 叠加；插件只注册 READY 或 ORDER 时不得覆盖基础规则。
- graph 默认件按功能分文件：边与方向策略在 edges、边信息修改在 routing、传播生成在 propagation；Graph 负责逐边投递，不要合并成一个自由修改状态的大组件。
- `ResponseParsed` / `TurnCompleted` 发布深拷贝载荷；EventStream 复用 HookBus 的注册
  快照，观察者不能通过修改事件或增删订阅改变当前发行语义。Graph 传播只传播
  实际执行的 Say。
- say 流式按 step 投影台词；每个 step 的 actions/effects 在该步提交后交付，不再
  等整个 Turn 结束，也不做跨 step 的缓冲区。`stream_say` 收到的是本步片段，最终
  `StepOutput.say_already_streamed` 按本步完整 say 去重；动作闸门只检查本步首段。
  每一步的 say 都是真实台词，工具轮不例外。中断时，已流出台词作为只含 say 的
  部分 step 写入历史，后续动作不执行；precommit 拒绝同样保留已说台词，stale 只
  保留台词并丢弃本步写命令。后续 step 失败不回滚先前 step。
- 边界闸门必须返回 bool，None/0/异常按拒绝处理；`GameSession.events` 只暴露订阅投影。
- 可声明 effect 的 `activation` 只能声明 never/auto，FORCE 保留给外部权威输入。
- 会议 middleware 改写后必须按原可信令牌重新校验 source/target 会话成员并重新盖章；
  取消清理需屏蔽后续取消，Act 嵌套动作使用深拷贝。
- 角色不能修改会话边或成员；只有外界通过 MeetingRuntime 的 cut/restore/join/leave
  接口修改，且终态会议拒绝修改。
- 不引入向后兼容层；直接改到最新设计并同步 tests/docs。
- 真实模型密钥只走环境变量。

设计理由、删除记录、验证欠账与完整版本演进见 `PLAN.md`；项目介绍与接入示例见
`README.md`。
