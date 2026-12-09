# npc-agent

**可扩展、低耦合的游戏 NPC 对话 Agent 框架。**

`npc-agent` 把游戏输入转换为节点 Effect，管理 NPC 的激活、排队、模型回合、角色间通信和游戏输出。核心只负责稳定机制，具体语义由插件、角色 Hooks、主体会话运行时或 host 扩展实现。

- 当前版本：`0.96.0`
- Python：`>= 3.11`
- 核心依赖：无
- 真实模型：通过 OpenAI 兼容 Provider 接入，支持能力声明与回退；密钥只读环境变量
- 离线基线：**473** 项测试、**12/12** 场景、**75** 项 Studio 测试

## 它是什么

npc-agent 面向“游戏里的 NPC 对话”这一层：游戏拥有世界真相、角色可见性和剧情分支，框架只负责把游戏给出的信号变成可控的对话回合，再把台词与动作交回游戏。

- **游戏权威**：角色知道什么、何时被告知，由游戏决定。
- **中性核心**：核心不判断语义、不传播、不排序、不记忆，只保证机制与数据完整性。
- **扩展优先**：记忆、检索、世界书、文本规则、会议流程等都以插件、Hooks、示例包或独立主体会话运行时落地。
- **诚实边界**：已交付输出不可撤回，失败只发布补偿事实；工具只读，世界变更统一走 action。

它不拥有游戏世界、剧情真相或角色可见性规则；不内置通用记忆、信念、关系、心情、检索、摘要或规划算法；不做消息去重，不承诺批次屏障或跨角色原子提交；不提供动作、效果或角色提交的流式执行；不允许角色给自己发送 Effect，也不允许角色自行修改拓扑。

## 30 秒理解

```text
游戏是权威驱动
    ↓
GameSession 接收输入
    ↓
Runtime 记录 Effect 观察并决定是否激活
    ↓
RoleRuntime 发放 AdmissionTicket
    ↓
Scheduler 按顺序与就绪条件叫号
    ↓
Turn 调用 RoleAgent：上下文 → 模型 → 工具 → 解析
    ↓
RolePatch 经 Role.apply_patch 提交，RoleStore 写入角色记录
StepCommands 交付为台词、动作和 Effect
    ↓
游戏执行动作；其他角色接收 Effect
```

一句话：**激活不等于运行，ticket 不等于 turn，effect 改其他角色，action 驱动外部游戏，tool 在回合内只读，say 是文本输出。**

## 核心能力

- 为多个 NPC 提供独立、并行的对话回合。
- 使用统一的 `NEVER / AUTO / FORCE` 激活三态；`FORCE` 可带 `preempt` 在提交点前抢占当前回合。
- 保证同一角色单票单回合与忙时准入。
- 提供 FIFO、优先级、aging、因果依赖和全局单飞调度。
- 支持沿通道传播已交付台词，以及受众、可见性和权限过滤。
- 支持可选 say 流式呈现：外部按增量接收，内部仍以完整回合原子提交。
- 将角色状态与历史建模为有序记录流的投影。
- 上下文支持历史前后/尾部深度注入、optional 块预算丢弃与逐项 token 统计。
- 通过插件注册激活、调度、路由、Effect、工具和动作；角色更新按模型/插件/宿主写入边界提交，模型默认只能写卡开放数据。
- 提供 `MeetingRuntime` 编排多角色会议。
- 提供独立 Studio 工作台进行项目编辑、运行、追踪与回放，SSE 推送 + 轮询兜底。
- 外部示例提供 World Info v2 / V2 卡导入、BM25 记忆、技能、提议与文本规则。

## 六条核心不变量

1. **游戏权威**：角色知道什么、何时被告知，由游戏决定。
2. **信息与工作分离**：感知到达即记录；是否开工是另一个决定。
3. **单票单回合**：一个角色最多一张在途票、一个活跃 Turn 和一个 pending。
4. **并行默认**：不同角色独立执行，上限为 `max_concurrent_turns`。
5. **FIFO 默认**：核心使用一条全局等待队列和 N 个匿名槽。
6. **Effect 唯一节点操作通道**：外部输入、节点交流与工作请求都走 Effect；角色自更新走 `RoleManager`，不能给自己发 Effect。

## 架构总览

```mermaid
flowchart TB
    Game[游戏引擎 / 脚本 / 测试替身]
    Adapter[GameAdapter<br/>InputAdapter]
    Session[GameSession]
    Pipeline[Pipeline<br/>组合根]
    Runtime[SingleRuntime<br/>统一对话门面]
    Node[RoleRuntime<br/>准入账本]
    Scheduler[Scheduler<br/>FIFO + N 槽]
    Turn[Turn<br/>单回合生命周期]
    Agent[RoleAgent<br/>上下文 / 模型 / 工具]
    Role[RoleManager / Role<br/>角色状态与不变量]
    RoleStore[RoleStore<br/>记录重放与角色仓储]
    Store[(StoreProtocol<br/>权威记录流)]
    Output[OutputGateway]
    Plugins[Plugins / Role Hooks]
    Graph[Graph<br/>拓扑 / 路由 / 传播]

    Game <--> Adapter
    Adapter --> Session
    Session --> Pipeline
    Pipeline --> Runtime
    Runtime --> Node
    Node --> Scheduler
    Scheduler --> Turn
    Turn --> Agent
    Agent --> Role
    Role <--> RoleStore
    RoleStore <--> Store
    Turn --> Output
    Output --> Adapter
    Plugins -. 注册规则与接缝 .-> Runtime
    Graph -. 关系 / 过滤 / 传播 .-> Runtime
    Turn -. Effect .-> Node
```

分层依赖只有一条方向：

```text
游戏 / Studio / 测试替身
  ↓
GameSession → Pipeline（组合根）
  ↓
interfaces / inbound / outbound
  ↓
conversation（runtime / graph / scheduler / meeting / plugins）
  ↓
role（角色域，最内层）
```

上层可以依赖下层，下层不能反向 import 上层。跨层读取只通过目标层的管理者或只读门面。

## 核心概念

| 概念 | 含义 |
|---|---|
| `RoleCard` | 角色的稳定身份、人格、目标、秘密与内容扩展数据 |
| `Role` | 单角色主对象：card / history / 开放 configs、知识水位与统一修改事务；运行依赖交给内部 RoleAgent |
| `RoleUpdate` | 字段级角色修改命令（card / history / configs） |
| `RoleManager` | 角色目录、生命周期与唯一跨层写入门面 |
| `RoleStore` | 角色记录的编码、首次打开、重放、增量检查点与原子提交 |
| `RoleAgent` | Role 内部的回合引擎：上下文、模型、工具与结果路由 |
| `Effect` | 外部输入与节点之间修改状态、交流或请求工作的唯一合同；禁止角色指向自己 |
| `AdmissionTicket` | 准入账本发出的取餐票；此时还不是 Turn |
| `PendingActivation` | 角色忙时持有的唯一工作意图批次（软待定 / 硬待定） |
| `Turn` | Scheduler 叫号后创建的一次完整执行生命周期 |
| `GameResponse` | Runtime 最终交给游戏的台词与已解析动作 |
| `Tool` | 回合内调用的只读能力，不产生游戏副作用 |
| `Record` | `StoreProtocol` 中一条有序的权威事实 |
| `HistoryEntry` | 写入时已渲染的角色视角历史（lane/text/trust），`seq` 是全局记录序号 |
| `HistoryObservation` | 投递层的中性感知事件（event_kind/modality/relation），由 history 渲染成条目 |
| `Message` | 发送给模型的请求消息，不等同于持久历史 |
| `ContextBlock` / `ContextPlanItem` | 本轮上下文块及其位置、深度、必选性与 token 统计 |
| `EventStream` | 实时观测已经发生的事实，不是控制协议 |

### 激活三态与工作需求

`Effect.activation` 是输入控制，所有触发共用同一条激活路径：

| 状态 | 行为 |
|---|---|
| `NEVER` | 只记录观察，不开回合，不调用模型 |
| `AUTO` | 经过全局硬闸门与角色级策略裁决；忙时进入软待定，settle 时再判 |
| `FORCE` | 必须开工，跳过激活策略；忙时进入硬待定，`preempt=True` 才在提交点前中止当前 Turn |

策略返回值不做三态：`ActivationDecision(activate, reason)` 只包含是否开工与
可观测原因，不携带强度，也不能代替发送方承诺“必做”。策略可以内部评分，但分数
不会进入 runtime 或插件 API。需要必做时发送方显式使用 `FORCE`。

默认策略由 `install_activation(api)` 绑定到所有未覆盖角色；需要单独修改某个
角色时使用 `api.set_role_activation_strategy(role_id, strategy)`，传 `None`
回退默认。`register_activation_policy` 仍表示所有角色共享的全局硬闸门。

### 四种外部影响不要混淆

- **Tool**：在 Turn 内向模型提供只读信息。
- **Effect**：外部输入与节点之间改变状态、交流或请求工作的唯一合同。
- **Action**：提交后要求游戏改变外部世界。
- **Say**：每个已提交 step 交付给游戏的台词。

## 上下文层级

| 层 | 内容 | 默认消息角色 | 压缩 |
|---|---|---|---|
| `STATIC` | 系统契约、世界观、persona、secrets、goals | system | 否 |
| `SLOW` | 稳定摘要、长期关系概况 | system | 否 |
| `APPEND_ONLY` | 已渲染交互历史 | 由条目 lane 决定 | 只允许这一层 |
| `VOLATILE` | 本轮检索、场景、关系、情绪、事实 | system | 否 |
| `TRIGGER` | 当前输入与回应要求（尾部消息，不是 `StabilityTier`） | 由投递方 `message_role` 决定 | 否 |

前四层是 `StabilityTier`；`TRIGGER` 是 `AssembledContext.trigger` 的尾部消息，由
`render_trigger` 生成，不能注册新的 TRIGGER 来源。同层来源先按
`ContextPolicy.source_order`，再按显式 `order` 排序；未声明 `order` 的来源默认排在
该层最后。新增来源只能选择现有四层，不能跨层移动。压缩插件只能拿到 `APPEND_ONLY`
消息，无法删改 system、角色设定或 trigger；当前触发观察也不会在历史里重复出现，
只在尾部呈现一次。

`ContextBlock` 支持 `position` / `depth` / `mandatory`：可以注入到历史之前、历史之后
或历史尾部指定深度；optional 块在预算不足时按注册逆序丢弃并在 plan 标记，mandatory
块仍超预算则构建失败。`AssembledContext.plan` 与 `ContextBuilt.plan` 提供逐项 token
统计，方便 Studio 与插件观测。

## 一次回合的完整流程

```text
外部 Effect 或插件 Effect
    ↓
入站 middleware / gate（外部 submit）
    ↓
路由 middleware（Effect）
    ↓
RoleRuntime.receive_effect（每节点串行）
    ↓
Effect Handler：先记录观察，再返回是否请求工作
    ↓
NEVER / AUTO / FORCE 激活裁决
    ↓
忙时 AUTO 进入软待定，FORCE 进入硬待定；preempt 可中止活跃 Turn
    ↓
AdmissionTicket 进入 Scheduler
    ↓
叫号后创建 Turn
    ↓
BUILD：组装四层来源 + 尾部 trigger，只压缩 APPEND_ONLY 历史，记录 knowledge_upto
    ↓
每个 step：RoleAgent（Provider → ResponseParser → ResultRouter）
    ↓
PreparedStep → S11 提交前策略 → generation / revision 校验
    ↓
READY：解析 actions / effects，发布 ResponseParsed
    ↓
COMMIT：Role.apply_patch 原子提交 RolePatch（含历史）
    ↓
RolePatchCommitted(step)
    ↓
DELIVER：发送本步 Effect（wait=False）→ OutputGateway
    ↓
执行本步 tool_calls；有工具则进入下一 step，否则结束
    ↓
TurnCompleted（聚合 steps）→ TurnSettled
    ↓
RoleRuntime 结算 pending，再放行下一张票
```

提交点是关键分界：

- 每个 step 提交前可以取消或中止；
- 已提交 step 不可撤回，输出失败只能发布补偿事实；
- 后续 step 失败不回滚已提交 step；
- Turn settle 之前不会释放该角色的下一张票。

模型返回 `stop_reason=length/max_tokens` 时，整批工具、动作、效果与角色更新都不执行，
只提交已经说出的台词；每个工具调用会收到 `ToolRejected(reason="stop_length")`。

## 快速开始

### 1. 运行离线 Demo

在仓库根目录执行：

```bash
python -m tests.examples.demo
```

默认使用 `tests.support.mock_provider.MockProvider`，不需要安装模型依赖或配置密钥。

常用命令：

```text
/talk blacksmith       切换对话对象
/wave                  向村庄广播挥手
/notice 0.9 有贼！     广播环境事件并观察激活裁决
/state                 查看游戏状态
/runtime               查看准入与调度状态
/graph                 查看通信拓扑
/tools elder           查看角色工具白名单
/quit                  退出
```

运行开发者高层动词的三幕剧情示例：

```bash
python -m tests.examples.story_demo
```

### 2. 启动 Studio 工作台

```bash
python -m studio init my-npc-project
python -m studio serve my-npc-project
```

然后访问终端显示的本地地址，默认绑定 `127.0.0.1:8765`。三个内置故事案例可直接运行：

```bash
python -m studio serve studio/examples/greyhaven.json
python -m studio serve studio/examples/whisper.json
python -m studio serve studio/examples/council.json
```

Studio 支持角色/场景编辑与增删、场景运行、脚本回放、单步剧情执行、剧本步骤增删改移、
事实/通道/场景增删、事件追踪、角色变化面板、项目显式保存、整份状态导入导出和
SSE 自动刷新（断线回退轮询）。剧情脚本可直接使用
`receive/announce/tell/notify/ask/speak/say` 高层动词，并在界面中选择目标、
说话者、听众、回应受众、激活、抢占、匿名、传播深度与听众反应。场景也可编辑来源、
激活、呈现方式、传播深度与听众反应；内置场景默认 `max_depth=0`，避免运行场景时
沿角色边持续级联。

指定 `save_dir` 时记录写入 SQLite WAL 存档 `records.sqlite3`；UI 快照与事件窗口会按
敏感字段和已知秘密值脱敏，`export_state` 保留完整记录供恢复；未保存编辑会在顶栏标示，
输出与事件只展示最近窗口；用量面板展示 token、缓存命中、成本与每角色合计。

> Studio 没有鉴权，不应直接暴露到公网。

### 3. 接入真实模型

安装可选 Provider 依赖：

```bash
pip install -e ".[llm]"
```

设置环境变量：

```bash
export NPC_LLM_BASE_URL="你的 OpenAI 兼容服务地址"
export NPC_LLM_API_KEY="你的密钥"
export NPC_LLM_MODEL="你的模型名"
```

运行：

```bash
python -m tests.examples.demo --provider openai
```

真实密钥不得写入代码、角色卡、项目文件或提交到 Git。

## 游戏接入

常规接入使用：

```python
from conversation.role import RoleCard
from conversation.types import Activation
from pipeline import build_game_session

session = build_game_session(
    adapter=game_adapter,
    input_adapter=input_adapter,
    llm_provider=llm_provider,
    context_builder=context_builder,
)
```

其中：

- `game_adapter`：提供角色已知视图，并执行游戏动作。
- `input_adapter`：把引擎事件转换为节点 Effect。
- `llm_provider`：实现稳定模型调用合同。
- `context_builder`：收集上下文来源，并可注入压缩策略。

主要 API：

```python
await session.start()
await session.open_role(RoleCard(id="elder", name="村长"))

await session.submit_engine_event(engine_event)
await session.perceive_role("elder", {"text": "你好"}, activation=Activation.FORCE)

view = session.get_role_view("elder")
history = session.get_role_history("elder")
records = session.get_role_records("elder")

await session.wait_idle()
await session.stop()
```

`GameSession.events` 只暴露订阅投影，外部不能伪造提交事实。游戏状态导入导出只有在适配器实现对应可选端口时才可用。

### 高层对话动词

`GameSession` 在低层 `submit/perceive` 之上提供一组面向游戏/剧情的原子动词，返回
`InteractionResult`（`delivered`、`reason`、`turn`、`changes`，以及 `replied`/`say`）。
普通接入优先使用这组动词；需要完全控制 Effect 字段时再用 `receive`。

| 动词 | 语义 |
|---|---|
| `receive(role, payload, ...)` | 全参数逃生口；可指定 activation、interrupt、message_role、history、meta、wait |
| `tell(role, text)` | 只记录事实，不请求开工（NEVER） |
| `notify(role, text)` | 记录消息，由角色策略决定是否回应（AUTO） |
| `ask(role, text)` | 必须开工并返回回合（FORCE），可用 `interrupt` 抢占 |
| `speak(role, note="")` | 无外部消息，主动开工 |
| `say(source, targets, text, ...)` | 外部剧本台词直投目标；`targets=None` 表示全场 |
| `announce(text, roles=None, ...)` | 向一组角色广播环境消息；默认 NEVER，逐角色幂等 |
| `connect/disconnect(a, b, ...)` | 边 + 权限一次配置（双向、can_respond、visible、writes、max_effects、transform） |

传播控制：

- `max_depth` 限制本回合发言的传播层数；`0` 表示只输出给游戏，不传给其他角色。
- `speech_activation` 决定当前层听众是只听（NEVER）、可回（AUTO）还是必须回（FORCE）。
- `whisper=True` 只改变身份呈现；匿名定向发言不会补 `source_id`。
- `InteractionResult.changes` 汇总本次回合已提交字段与越界拒绝字段。

剧本 `say` 不写来源角色自身历史，也不经过输出 adapter；它是游戏已知的外部台词，
展示/字幕由游戏侧负责。

## 扩展方式

### 表层 PluginAPI：叠加规则

```python
def setup(api):
    api.register_activation_policy(my_activation_policy)
    api.register_scheduler_order(my_order)
    api.register_scheduler_readiness(my_readiness)
    api.register_route_middleware(my_route)
    api.register_precommit_policy(my_precommit)
    api.register_effect("my_effect", my_handler)
```

激活策略返回 `ActivationDecision(activate, reason)`；`activate` 决定是否开工。
忙节点上 `AUTO` 进入软待定，`FORCE` 进入硬待定，`FORCE+preempt=True` 在提交点前
中止当前 Turn。固定规则直接返回这个结论；需要评分时使用 `conversation/activation/` 的
`threshold_activation`，分数只在策略内部计算。默认环境策略也位于该目录，也可以通过
`install_activation(api, strategy=...)` 注入自定义策略。单个角色可用
`api.set_role_activation_strategy(role_id, strategy)` 覆盖默认策略，
`register_activation_policy` 则是所有角色共享的全局硬闸门。`Pipeline` 与
`GameSession` 也提供同名薄封装。可注册项还包括工具、动作和 Effect；角色更新
由模型输出的 `role_updates` 声明，不通过插件注册。所有注册都由插件 API 账本
统一撤销，插件关闭时逆序清理。

背景工作使用 `api.spawn` / `deliver_effect_later`：任务由 PluginHost 跟踪，
blocking 任务在下一轮 prepare 前等待，background 任务不阻塞 `wait_idle` 但关闭时取消。
事件回调里不要直接开新回合，也不要写历史；需要派生输入时投递 Effect。

### Role Hooks：插入角色相位

用于调整：

- 上下文构建后；
- 模型请求参数；
- 模型响应解析后；
- 工具调用前后；
- 工具循环继续前。

Parser 与 ResultRouter 是装配期能力，不放进 Role Hooks 的相位覆盖栈。长期上下文
来源通过 `session.register_context_source` 装配；一次性临时块用
`ContextProtocol.add_block`。

### Extension：替换执行骨架

需要自定义入站协议、会议流程、输出策略或 Turn 顺序时，继承 `SingleRuntime` /
`RoleRuntime` / `Turn` 等基类，并通过 `runtime_cls` 显式装配。

判断标准只有一条：

> 是给现有流程加规则，还是替换流程本身。

加规则用 Plugin；替换完整会话流程用 `conversation/meeting/` 或独立主体会话包；
替换 turn/commit/output/调度骨架用 runtime 子类。具体替换点见 `AGENTS.md` §9.2。

### 外部示例包

| 示例 | 演示 |
|---|---|
| `examples/lorebook/` | BM25 记忆、World Info v2 条目激活、V2 角色卡导入、`recall` 只读工具 |
| `examples/skills/` | 技能目录、按需正文、allowed-tools 闸门、模板展开 |
| `examples/proposals/` | proposal 只读工具 + 回合缓冲 + `after_parse` 合并 |
| `examples/text_rules/` | input/output/prompt 正则与宏替换 |

这些示例都可以由宿主按需装配，不进入框架核心；需要自己的记忆、检索或规则时，优先
照此实现插件或 contributor，而不是修改核心。

## 默认预设

| 预设 | 内容 |
|---|---|
| `minimal` | 仅核心机制 |
| `standard` | 动作、角色卡更新、激活、传播、受众 |
| `causal` | `standard` + 因果依赖与就绪唤醒 |
| `full` | `causal` + 通道权限与模型 Effect Guard |

预设只通过 runtime 安装组件，不隐式建图。拓扑与权限由游戏通过 `ChannelPlan` 记录，再用 `session.update_edge` 显式建图。

## 多角色通信与调度

### Graph

- `graph.py`：统一门面 `Graph`，由 runtime 持有；成员、边、逐边策略、路由与传播投递都从这里走。
- `topology.py`：在场成员与静态出边，精确边覆盖通配边策略。
- `edges.py`：有向通道 `source → target`，携带本方向 policy 与可选 transform。
- `routing.py`：权限、可见性和定向受众过滤（内部实现）。
- `propagation.py`：从实际执行的 `Say` 生成 speech Effect，并负责单条/批量分发（内部实现）。
- `subgraph.py`：只服务 meeting 的会议全连接图，不修改全局拓扑。

Runtime 在 `TurnCompleted` 调用 `Graph.transmit_turn`；Graph 组织出边，propagation 负责单条/批量分发，routing 在投递前按有向边策略与 transform 修改信息。节点不需要知道拓扑。

### Scheduler

- `Scheduler`：唯一功能门面，拥有 FIFO 队列、N 个匿名槽、规则组合与取消/查询。
- `FifoRule`：默认全局 FIFO。
- `PriorityRule`：按 `meta.priority` 降序。
- `AgingRule`：等待越久，优先级越高。
- `CausalRule`：`meta.depends_on` 中的 Turn 全部提交后才就绪。
- `SerialRule`：全局同时只允许一个 Turn。

ORDER 与 READY 相互独立：ORDER 决定候选顺序，READY 决定现在能否执行。被 READY 持留的票会留在队列，但不会阻塞后面的就绪票。插件通过 `register_scheduler_order` /
`register_scheduler_readiness` 注册，宿主经 runtime 交给 `Scheduler` 组合。

### 多角色会议

`MeetingRuntime` 在 `SingleRuntime` 之上增加会议协议：

- 成员预约与加入退出；
- 当前发言人和 floor 编排；
- 会话私有边；
- audience / visibility；
- 结构化 `MeetingAct`；
- 取消、超时和终态快照；
- 会议记录与回放：`MeetingRecorder` 在权威点落 `meeting_*` 记录，可按 `meeting_id` 重放转录与终态。

同一场会议内部串行，不同会议可以并行；一个角色同一时刻只能属于一个会议。
当前不实现会议 Turn 与私有单角色任务真正并行，因为这需要改变单票单回合不变量。

## 记录、历史与输出

### StoreProtocol 是最小持久化门面

```python
append(kind, data)
append_many(items)
read(after_seq=..., limit=..., kind=...)
```

它只保证 `seq / kind / data` 的顺序保存和读取，不解释业务语义。

默认实现：

- `MemoryRecordStore`：内存记录；
- `JsonRecordStore`：提交标记 JSONL 持久化，批量追加掉电不留前缀；
- `SqliteRecordStore`：SQLite WAL，单事务原子批次，Studio 存档默认后端。

角色卡和交互历史都是记录流的投影。关闭角色不会额外 flush，因为所有变更已经在写入时提交；历史投影可从记录流重建，重开角色即恢复权威历史。角色检查点是增量日志：基帧保存完整状态，后续帧只追加新增历史，日志膨胀时压缩成新基帧；检查点损坏或锚点不符时回退到记录流全量重放。

StoreProtocol 是**无语义的共享底层设施**，不是 role 专属功能：组合根创建唯一实例并注入 role / runtime / meeting，全局 seq 使一条记录流即可全量回放。各域拥有自己的编码门面，只写自己的 kinds——`RoleStore`（role_*）、runtime（turn_*/effect_* 等）、`MeetingRecorder`（meeting_*）。**写是窄口追加、立即提交、不跨域写；读是分层投影**：组合根/审计读全量做存档回放，域门面按 identity+kind 投影，角色只见自己的历史投影，永不接触原始流，插件经窄口 `PluginRecords` 读写。记录种类的分类与写读配对（STATE/AUDIT/DERIVED）由 `record_contract.py` 登记并由契约测试守护。

### 输出是提交后的事实

`RolePatch` 提交成功后才进入 DELIVERING：

1. 发送已经解析的 Effect；
2. 构造 `StepResult`；
3. 通过 `OutputGateway` 交给游戏；
4. 记录实际执行的动作；
5. 发布 `TurnCompleted`。

输出失败不会清空已执行动作前缀。框架发布 `CompensationNeeded`，但不会假装能够撤回已经交付的游戏副作用。

### 工具与角色写入

工具是回合内的只读能力，调用参数按注册 schema 校验；工具调用与结果会以
`tool_call` / `tool_result` 记录留存，并在下一步提交前写回角色历史。改变游戏状态
必须使用 actions，而不是工具副作用。

角色修改统一走字段级 `RoleUpdate` / `RolePatch`，由 `RoleManager.apply` 提交。
写入来源分模型、插件、宿主与内部四类，`RoleWritePolicy` 按字段路径白名单校验：
模型默认只能写 `card.data`，插件可写卡内容与 configs，内部只写历史。越界更新整体
拒绝，模型越界还会发 `RoleUpdateRejected` 事件。

## 目录与职责

```text
conversation/             对话核心
├── role/                 最内层角色域
│   ├── role.py           单角色卡、历史投影、写入口与不变量
│   ├── manager.py        角色目录与统一门面
│   ├── protocols.py      能力协议、内部端口与六个 hook 回调
│   ├── services.py       Role 写事务、快照与历史投影实现
│   ├── types.py          角色层共享数据合同与命令类型
│   ├── agent/            固定 Agent 执行骨架
│   ├── context/          上下文来源、压缩合同与可选压缩实现
│   ├── provider/         OpenAI 形式 / 重试 / 模型路由 / 能力裁剪 / 回退链
│   ├── store/            记录存储
│   └── hooks/            角色相位 Hooks
├── runtime/              准入、Turn、输出与只读投影
├── meeting/              多角色会议协议（与 runtime 齐平）
├── graph/                拓扑、纯通道边、路由、传播、私有子图
├── scheduler/            Scheduler 门面、ORDER/READY、因果、优先级、单飞
├── plugins/              插件基础设施
├── actions.py            Say 与动作注册表
├── effects.py            Effect 注册表与默认效果
└── types.py              对话层共享中性合同 + 实时事实总线

interfaces/               游戏边界插件 API
inbound/                  输入端口、引擎事件与受众适配
outbound/                 动作闸门与输出分发
pipeline/                 组合根、游戏会话、适配器、预设、通道计划
examples/lorebook/        外部记忆插件：BM25 / World Info v2 / V2 卡导入 / recall
examples/skills/          外部技能插件：元数据索引 / read_skill / allowed-tools
examples/proposals/       外部提议插件：proposal tools / 回合缓冲 / 最终提交
examples/text_rules/      外部文本规则：input/output/prompt 正则与宏替换
studio/                   独立项目工作台与本地网页 UI
tests/                    功能测试、场景、示例与内容资源
```

框架包直接位于仓库根，没有额外的 `npc_agent/` 外层；例如
`from conversation.runtime import SingleRuntime`。更细的文件清单与依赖边界见
`AGENTS.md` §10 与 §4.3。

## 测试与验证

```bash
python -m tests
python -m unittest discover -s tests -t .
python -m unittest discover -s tests/functional -t .
python -m unittest discover -s tests/scenarios -t .
python -m unittest discover -s studio/tests -t .
python -m tests.scenarios.run_all
```

当前离线基线（全量回归通过）：

- 全量套件：473 项（功能测试 + 场景验收）；
- 业务场景脚本：12 个（12/12 通过）；
- Studio 测试：75 项。

场景覆盖村庄广播、多轮对话、因果传播、记忆、会议、主动型角色、灰港故事与组合存档。
灰港五幕的主路径是“镇子得救、守夜灯重亮、镇长认罪、塞拉斯被制服、无死亡”，并
覆盖不救莉亚、弱证据、与塞拉斯交易、承诺破裂等关键分支。

修改 import 关系后，还应运行架构边界测试：

```bash
python -m unittest tests.functional.test_architecture
```

真实模型冒烟使用 `NPC_LLM_*` 环境变量，不进入默认离线套件。

## 设计边界

- 已交付输出不可撤回，只能补偿。
- `wait_idle()` 等待无运行中 Turn 且无可派发票；被依赖条件持留的票不算忙。
- 因果依赖中止后，既有依赖工作保持持留，新依赖工作被拒绝。
- 记忆、UI、世界状态和通用存档格式属于外层能力。
- 框架不追求向后兼容，允许直接删除旧合同并同步测试与文档。
- 压缩只作用于本轮 prompt 的历史视图，不修改角色权威历史。
- 节点的拓扑传播默认关闭；standard 预设才启用沿边传播。
- Studio 仅限本机使用，没有鉴权，不得直接暴露到公网。

## 进一步阅读

- [AGENTS.md](AGENTS.md)：当前架构、依赖边界、类型归属、编码规范、执行机制与接手清单。
- [PLAN.md](PLAN.md)：设计依据、删除/保留台账、路线图、借鉴证据与完整版本演进。
- [tests/examples/demo.py](tests/examples/demo.py)：完整游戏接入示例。
- [tests/examples/story_demo.py](tests/examples/story_demo.py)：高层动词与传播控制示例。
- [tests/scenarios](tests/scenarios)：端到端业务场景。
- [studio](studio)：独立项目工作台。
