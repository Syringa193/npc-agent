# npc-agent 设计依据与路线图（v0.70.0）

> 状态：设计已实现。当前实现指南在 `AGENTS.md`，本文件不再是 v0.50 的分阶段实施规格。
> 它回答三个问题：**为什么核心只保留这些机制、什么时候该写插件或 extension、
> 接下来还准备做什么**。版本演进见附录 A。

## 0. 文档定位

| 文档 | 回答的问题 | 更新时机 |
|---|---|---|
| `AGENTS.md` | 现在是什么、入口在哪、改动要守什么规则 | 结构、合同、基线发生变化时 |
| `PLAN.md` | 为什么这样取舍、扩展边界、未排期方向、历史决策 | 设计原则、extension 判断或路线变化时 |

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

0.50 起的方向是：**核心只做机制，语义全部交给插件组合；需要替换流程时才用 extension。**

### 1.2 两条最高准则

1. **核心简单**：默认不判断语义、不传播、不排序、不记忆。核心只保证
   “中性信号 → 回合 → 输出”的机制与数据完整性。
2. **扩展不能更难**：核心简单不能以“插件插不进去”为代价。发现常见功能无法
   用插件实现时，先补**通用接缝**，而不是把语义写回核心。

### 1.3 责任阶梯

| 层 | 负责 | 不负责 |
|---|---|---|
| 核心机制 | 单槽位、顶替、generation、FIFO+N 槽、effect 注册表、提交/交付、观测事实 | 判断谁该说话、传播、排序、记忆 |
| plugins | 给现有流程加规则或接缝：闸门、顶替策略、调度规则、路由、effect handler、工具/动作 | 替换整个回合/输出/调度结构 |
| extension | 替换一个完整流程：输入协议、会话生命周期、回合顺序、输出策略、调度器结构、节点状态机 | 用规则就能表达的先后/权限/传播 |
| role hooks | 角色内部上下文、LLM 请求、解析、工具钩子的增量逻辑 | 节点调度与拓扑 |
| inbound / outbound | 游戏输入输出适配与边界闸门 | 对话语义 |

这条阶梯是判断“代码放哪”的第一依据。

### 1.4 非目标

- 不做消息去重、自动重试投递、全局因果排序器的内置实现；
- 不内置记忆/信念/关系/心情/检索/摘要/规划；
- 不追求任意版本兼容；
- 不把游戏世界模型搬进框架；世界真相、位置、证据、分支仍在游戏侧。

### 1.5 最简主体必须保留完整接缝

“核心最简”不是删除所有上下文与组合协议，而是只保留**不变量、固定相位、稳定合同和可组合注册点**。
0.69 据此补齐四类通用能力：

1. **决策上下文**：激活、顶替、角色钩子拿到显式角色/回合身份；插件可查询历史、
   当前请求与角色已知游戏视图，不必用闭包或私有字段拼状态。
2. **数据形状归注册项**：Action、可声明 Effect、Tool 各自拥有 codec/schema；
   核心不替插件猜字段类型，也不限制为字符串。
3. **正交组合**：调度 ORDER 与 READY 分开注册，由 `CompositeRule` 组合；
   因果、优先级、全局单飞不再争抢一个全局规则槽。
4. **完整边界**：所有 submit 信号可过输入 middleware/gate；模型生成后、提交前
   允许 `PreparedTurn` 策略改写或拒绝，已有工具副作用走补偿事实。

这些是机制和合同，不是游戏语义。RoleAgent/agent loop 的可替换工厂仍待单独讨论，
本轮不引入该 role 执行引擎变体。

0.70 进一步区分**稳定机制字段**与**开放内容**：角色 id、投递、回合身份等直接
声明；游戏新增信息进入 `PerceivedEvent.payload`，角色新增变量进入 `RoleCard.data`。
持久历史不再提前变成 LLM 的 user/assistant 文本，而是保存中立 `HistoryEntry`，
由上下文 contributor 决定如何渲染。Effect 只保留来源、目标、kind、控制字段和
开放 data/meta，不再同时携带 event/text 等重复内容快捷字段。

提交前审计补上三个完整性缺口：Effect handler 异常在节点入口隔离为拒绝回执，
不再截断已提交回合的输出；角色 transform 钩子始终保留 `(context, payload)` 链式
信封，插件可真正改写载荷；内容加载器正确合并显式 `RoleCard.data` 与未知顶层字段。

## 2. 核心模型与不变量

### 2.1 六条 invariant

| Invariant | 含义 | 为什么必须在核心 |
|---|---|---|
| 游戏权威 | 节点知道什么、何时被告知，全由游戏决定 | 框架不能替游戏判断“谁应该听到/看到” |
| 信息与工作分离 | 感知到达即记录；是否开工是另一个决定 | 顶替/取消不能丢信息，观察必须住在历史里 |
| 单槽位 | 一个节点同一时刻最多一个请求（queued 或 running） | 避免同角色并发回合破坏历史与提交顺序 |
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
| tool | 回合内 LLM 调用的能力；执行在 role 域 | 工具不是节点 effect，也不是游戏输出动作 |
| history / LLM message | `HistoryEntry` 保存中立历史；`Message` 只服务模型请求 | 观察先记录后排队；渲染权归 contributor |

为什么 graph 只有边、节点不知道拓扑：角色输出后是否需要传播、传播给谁，是插件/游戏
的策略。节点只产生自己的响应；订阅 `HistoryCommitted` 的插件查 topology 并投递
speech effect。这样核心不承担消息层，改图也不会直接改节点。

### 2.3 单槽位、generation 与提交

核心完整性的设计组合：

1. **先记录后排队**：perceive handler 先写 observation 并立即持久化，再决定是否激活。
   顶替、取消或 intake 拒绝只丢弃工作意图，不丢已到达信息。
2. **每节点串行**：`receive_effect` 用节点锁串行化，并发 effect last-wins。
3. **generation 失效**：每次顶替递增；提交前校验，旧 LLM 结果绝不提交。
4. **原子提交点**：模型生成后先过 `PreparedTurn` 提交前策略，再校验 generation →
   写历史 → 发 `HistoryCommitted`；随后投递响应声明的 effects 并交付输出。
   提交后只能补偿，不能撤回。提交前拒绝或令牌失效时，已有工具副作用只发补偿事实。
5. **回执落地**：被顶替/取消的请求以 None 结束，不悬空。
6. **快照读**：上下文读历史快照，构建期间新观察不会插入正在组装的上下文。
7. **可信投递回执**：`deliver_effect` 返回 `EffectReceipt`；路由用 `EffectDrop` 保留
   拒绝原因。受理不等于开工，也不等于模型输出一定产生回合。

这些机制缺一不可；插件可以在其上增加缓冲、依赖、权限，但不能绕过。

### 2.4 输出与补偿

- 回合提交即交付，先完成先输出，不按批次打包。
- 空输出跳过交付，但仍发 `TurnCompleted`。
- 文本和动作按回合原子交付；当前不提供半成品流协议。
- 已交付输出、已执行的工具副作用不可撤回。核心只发 `CompensationNeeded`：
  `output_failed`、`tool_side_effect`、`close_postcommit`。补偿是游戏/插件责任。

## 3. 插件与 extension 边界

### 3.1 插件：给现有流程加规则

插件应保持**正交原子**，常见组合通过预设叠加，不写单体大插件：

- 激活裁决 + 忙时策略 → `intake`；
- 提交后沿边传播 → `propagation`；
- 因果依赖 + 就绪/持留 + 全局单飞 → `ordering`；
- 调度排序 + 按请求等待时间增长的 aging → `priority`；
- 定向发言/私聊标记 → `audience`；
- 通道激活许可、可见性与改边取消 → `edge_permissions`；
- 模型效果 writes 限制与每回合配额 → `effect_guard`；
- 判断器闸门 → `decision`；
- 卡更新 → `card_updates`；
- 动作类型 → `default_actions`。

组合关系靠预设表达：`causal = standard + ordering`，
`full = causal + edge_permissions + effect_guard`。ORDER 与 READY 是独立接缝，
`priority` 与 `ordering` 可同时启用。`ChannelPlan` 在装配期显式绑定拓扑与权限；
`install_preset` 不建图、不从活角色隐式推权限，权限组件缺少
`channel_permissions` 时直接报错。

**顺序和因果始终属于插件层。** `ordering` 已提供 `meta.depends_on`、`is_ready`、
`HistoryCommitted` 后 `wake()` 与可选的 `SerialRule` 全局单飞；不需要为“内部对话
有先后”新增 extension 类。旧批次 barrier 没有恢复，因为全局单飞已经覆盖“不并行”
这一默认需求，批次内并行应由真正的会话协议或调度扩展定义。

### 3.2 extension：替换一个完整流程

判据只有一条：**是否需要替换流程，而不是给现有流程加规则或接缝。**

值得单开完整扩展类的场景：

| 场景 | 替换/组合点 | 说明 |
|---|---|---|
| 自定义输入协议与会话生命周期 | 自定义入站事件 + 侧表 + `RoleRuntime` / `ConversationRuntime` 子类 | 会议、审判、拍卖、谈判：输入不是普通感知，且需要会话级共享记录 |
| 替换回合执行顺序 | `TurnRunner._execute` | 改变提交、effect 投递、输出交付的先后；稳定入口仍是 `execute` |
| 替换输出交付策略 | `OutputGateway` / `_create_output_gateway` | 流式输出、批量交付、多角色原子输出 |
| 替换调度器结构 | `_create_scheduler` | 动态槽位、lane、资源池；不是只换一条 `SchedulerRule` |
| 多角色原子提交/群组事务 | `TurnRunner` / `ConversationRuntime` | 多个角色的回合必须全成或全败 |
| 自定义节点状态机 | `RoleRuntime` 子类 / `_create_role_runtime` | 节点需要插件侧表难以承载的状态与决策顺序 |

extension 文件按“一个完整替换流程”组织，不按单个类组织。一个完整扩展可以包含
DTO + 节点子类 + 运行时子类；拆成多个文件不会降低复杂度，还会让侧表与安装入口分散。

### 3.3 meeting 的定位

`conversation/extension/meeting.py` 同时包含：

- `MeetingRequest`：自定义入站事件；
- `MeetingRoleRuntime`：会议触发的激活/顶替放行与提交后记录；
- `MeetingRuntime`：按 `meeting_id` 隔离 transcript、串行执行会议、按参与者顺序
  逐个投递并生成下一位观察文本，结束后清理会话侧表。

其中激活/顶替/记录本身可以写成 S1/S10 插件或 `HistoryCommitted` 订阅；真正需要
extension 的是“自定义输入协议 + 会话级共享记录 + 阻塞式顺序编排”的组合。
如果只需要 A→B→C 的发言顺序、不需要自定义输入和会话记录，使用
`propagation` + `ordering` 即可。

### 3.4 不应使用 extension 的场景

- 只做顺序/因果/优先级：`ordering` / `priority` 插件；
- 只做定向发言：`audience`；只做通道权限/可见性：`edge_permissions`；
  只做模型效果写权限：`effect_guard`；
- 只做简单节点间传播：`propagation` 插件；
- 只做激活判断/温和接收：`intake` / `decision` 插件；
- 只做记忆/检索/摘要/关系：role hooks 默认组件或自定义 contributor；
- 只注册工具/动作/effect kind：`PluginAPI` 对应注册点。

### 3.5 extension 约束

- 只能 import 合同模块、runtime/scheduler 基类与 role 只读类型；
  runtime/plugins 永不 import extension（架构测试守护）。
- 不新增共享字段；扩展状态用 role_id/turn_id/(source,target) 侧表，或
  `meta` / `payload` / `plugin_config` 开放袋。
- 所有写入仍走 base 命令与 effect；会议输入也走公共 `perceive_role`，不能绕过
  boundary gate 或路由中间件。扩展可以覆盖骨架，但不能成为新的写入旁路。
- 需要框架新增钩子时，那是一次基类演进，不属于扩展作者的自由修改。

## 4. 设计账本

### 4.1 已删除的机制及原因

| 已删除 | 原因 |
|---|---|
| flow / depth / epoch / barrier 时序机 | 因果是插件语义；核心不需要全局时序状态 |
| ActivationState 三态、urgency 四档 | 激活判断与紧急度属于插件；核心只需 EffectResult 与显式 intent |
| inbox / steer / reload / QueuePolicy | 同角色多请求与重载策略交给 intake/插件；核心单槽位 + defer 足够 |
| GraphMessage 与图消息层 | 边是纯通道；传播由插件订阅提交事实后投递 effect |
| lane 票号机、per-role lane | 一条 FIFO + N 匿名槽即可表达默认并行与公平 |
| graph builder 接缝 | 拓扑边由游戏/装配方静态建立；节点输出后的传播由插件负责 |
| translate 模块 | 两个默认翻译函数适合内联为 RoleRuntime 钩子，不再保留独立层 |
| 直接改节点的旁路 API | effect 是唯一节点写通道；插件使用只读投影 + deliver_effect |
| 固定输入内容信封 | kind/description 曾迫使游戏先压成文本；现在内容与新增变量进入开放 payload |
| 历史与 LLM 消息共用模型 | user/assistant/kind/meta 曾提前决定渲染；现在 HistoryEntry 与 Message 分离 |
| Effect 的重复内容字段 | event/text 与 data/payload 重复；现在 handler 只解释开放 data |
| contributor 专属核心策略 | include_secrets/goals/game_view 曾绑死默认来源；现在来源开关走 allowed_sources，参数走 options |
| 过宽的游戏输入端口 | 世界状态读取与廉价状态更新不再是每个游戏必须实现的能力 |

### 4.2 保留的机制及原因

| 保留 | 原因 |
|---|---|
| EffectRegistry 与 `declarable` | 语义 kind 可扩展，同时防止模型越权声明内部效果 |
| S1/S2 闸门、S10 顶替策略 | 插件必须先于默认动作拦截，才能覆盖温和接收/拒绝/延迟 |
| SchedulerRule 的 ORDER + READY | 排序与持留是同一调度面的两个正交规则 |
| generation 与单槽位 | 数据完整性与并发正确性的最小集合 |
| 先记录后排队 | 保证顶替/取消不丢信息，软 steer 免费获得 |
| 原子输出与补偿事实 | 诚实处理不可撤回副作用，不假装能回滚 |
| EventStream 观测事实 | 插件、日志、场景测试共享同一套可订阅事实 |
| RoleView / ReadOnlyRoleRuntime | 跨层只读边界由投影与访问控制保证 |

### 4.3 保留的可选缺口

- **原地 reload steer**：保留调度许可并灌入在途 LLM。当前软 steer
  （defer + 观察入历史）已覆盖常见需求，原地 reload 是可选接缝，不默认实现。
- **流式输出**：当前按回合原子交付。若要做，属于 extension 的输出网关替换，
  同时必须定义“已发文本不可撤回”的补偿事实。

## 5. 路线图

以下方向尚未排期；触发条件来自真实使用需求，而不是为了填满框架。

### 5.1 近期验证

| 方向 | 目标 | 开始条件 |
|---|---|---|
| 真实模型小样本 | 用环境变量接入真实 provider，验证秘密门控、动作输出、承诺破裂拒绝 | 有可用的模型端点与稳定提示词 |
| 真实引擎接入 | 把 `GameInputPort` / `GameOutputPort` 接到真实游戏事件循环 | 有最小可回放的游戏场景 |
| 场景扩展 | 增加更多 authored scenarios，覆盖插件组合和 extension 候选 | 新功能进入默认栈或骨架变更时 |

### 5.2 可选能力

| 能力 | 位置 | 前置设计 |
|---|---|---|
| 流式输出 | extension 输出网关 | 半成品流协议、取消补偿、动作原子交付 |
| 原地 reload steer | runtime 可选接缝 | 保留调度许可、在途 LLM 注入、过期 generation 处理 |
| 拓扑/记忆/插件状态持久化 | 游戏侧或插件 | 明确的快照格式与恢复顺序 |
| 插件热重载/依赖/沙箱 | 插件宿主演进 | 隔离边界、卸载顺序、后台任务收敛 |
| 多场景/大图管理 | 组合根或游戏侧 | 拓扑与角色生命周期边界 |

### 5.3 不需要排期的方向

- 核心内置记忆/关系/心情/规划：默认组件或 role hooks 已足够；
- 核心内置因果/优先级/定向发言：默认插件已经提供；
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
2. 只能加规则时走 plugins；需要替换流程时走 extension；不得两边都改。
3. 新增共享字段前，先尝试侧表、`meta`、`payload` 或 `plugin_config`。
4. 任何新语义都要有对应场景或功能测试；跨层 import 改动跑架构护栏。
5. 同步更新 `AGENTS.md`；设计理由、删除项和路线变化更新到本文件。
6. 不保留向后兼容层；直接改到最新设计并同步测试与文档。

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
| 0.70 | 合同去过度设计：稳定控制字段与开放 payload 分离，HistoryEntry 与 LLM Message 分离，Effect 瘦身，RoleCard 开放 data，ContextPolicy 通用化，游戏输入端口拆为可选能力 |
| 0.69 | 补全插件接缝：决策/角色钩子上下文、历史与角色游戏视图、ORDER/READY 组合、Action/Effect/Tool codec、异步 Effect、输入 middleware、PreparedTurn 提交前策略；会议按 meeting_id 隔离 |
| 0.68 | 补回功能审计缺口：入站 gate、工作 meta、观察持久化、传播来源、aging、模型效果权限/配额与准确统计；拆分正交权限插件，引入 ChannelPlan 与 install_preset |

> 0.70.0 的基线：116 tests / 9 scenarios / demo + 4 示例插件冒烟通过。
> 本文档只保留决策依据和路线；具体合同、入口和操作步骤以 `AGENTS.md` 与代码为准。
