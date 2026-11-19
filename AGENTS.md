# npc-agent 项目指南（交接版）

> 当前版本：**0.32.0** ｜ 基线日期：2026-11-19
> 离线测试：**121 个全部通过** ｜ 开发者场景：**6/6 通过**
> demo 与 4 个扩展均已冒烟通过（exit 0、无 traceback）。
> 0.32.0 为命名统一（activation / plugin_views / role_state / TurnRequest），仅改名、不改行为。
> 框架级边界与机制已收口（P1 全清）；剩余为具体功能（见第 13 节 P2 下手点）。

## 0. 一页速览

**是什么**：一个可扩展、低耦合的游戏 NPC 对话 agent 框架。它以插件形式被游戏调用，游戏是权威驱动；框架只负责"中性信号 → 回合 → 输出"的机制与注册点。

**不是什么**：
- 不知道玩家/动作/游戏语义，不做消息去重；
- 不内置记忆、信念、关系、心情、检索、摘要、主动规划；
- 不内置游戏内容、默认激活判断、默认效果/动作；
- 不追求向后兼容（demo 级最新版本，允许干净破坏）。

**当前阶段**：
- 对话层（graph / scheduler / role / runtime）与组合根 Pipeline 已完成隔离收口，可以按域深改。
- 框架级边界与机制已收口：信号分类学 + 四档紧急度 + PatchRole、输入适配器协议 + 广播参考件、steer 多意图合并、通用改边对账、统一补偿合同、定向发言参考件、P0 因果链观测事件。
- inbound / outbound 已有端口协议 + 适配器协议 + 参考件；接真实引擎只需实现端口与适配器，对话层无需再改。
- 剩余工作是**具体功能**（记忆/检索/流式/多场景/持久化等），各自有明确扩展接缝，见第 13 节 P2 下手点。

**关键入口**：
- 系统组合根：`npc_agent/pipeline/core.py`
- 对话层唯一膜：`npc_agent/conversation/runtime/runtime.py`
- 三层插件入口：`interfaces/`、`conversation/plugins/`、`conversation/role/hooks/`
- 深入设计说明：`WAVEFRONT_DESIGN.md`
- 导入边界护栏：`tests/test_architecture.py`

## 1. 设计原则（改动前必读）

1. **游戏权威**：角色获取信息的唯一正规途径是外界。传不传、传什么、是否算直接对话，都由游戏决定。
2. **极简核心**：默认激活闸门放行、效果/动作注册表为空、调度默认 FIFO；默认不判断、不解释语义、不带游戏内容。
3. **外部可扩展**：新能力优先通过 interfaces / plugins / hooks / contributor 增加，不往核心塞默认实现。
4. **无去重**：消息重复/丢失由开发者的建图与输入设计负责。
5. **类型最小可见**：内层专用类型不外露；内外共用放外层；平行层共用放 shared。
6. **无向后兼容**：可以直接重命名/删除；同步更新 demo、scenarios、tests、文档即可。
7. **真实模型密钥只走环境变量**：`NPC_LLM_BASE_URL` / `NPC_LLM_API_KEY` / `NPC_LLM_MODEL`，禁止硬编码。

## 2. 总体分层

```text
游戏引擎
  ↕ GameInputPort / GameOutputPort（Protocol 端口）
inbound 适配器            outbound 分发器
  └────────→ Pipeline（组合 + 传话）←────────┘
                     ↕
            ConversationRuntime（唯一膜 + 协调）
            ├─ graph：静态成员与边
            ├─ scheduler：队列/lane/预算/LLM 槽
            └─ role：静态档案 + 对话历史 + 回合引擎
```

- **Pipeline 只组合前后两端**：接收 inbound/outbound 端口、provider、context builder、role store 与配置；对外只传话（submit 进、TurnResult 出），不暴露 graph/scheduler/roles 等活对象。
- **runtime 是对话层唯一入口/出口**：外部只通过 runtime 的少量命令交互；runtime 内部创建并协调三组件。
- **graph 只描述关系**：成员 + 边，不存 epoch/phase/inbox/激活状态，不执行投递。
- **scheduler 只发资源许可**：不 import graph/role/runtime，只接收 TurnRequest 与 executor。
- **role 只持久领域**：静态角色卡/档案 + 对话历史 + context/provider/agent_loop/hooks；不 import graph/scheduler/runtime。
- **plugins 是第二层表面插件**：目录在 `conversation/plugins/`，实例由 runtime 持有，按固定相位执行。

### 依赖方向（由 `tests/test_architecture.py` 守护）

| 模块 | 允许依赖 |
|---|---|
| `shared/` | 只依赖自己 |
| `interfaces/` | shared + interfaces |
| `inbound/` | shared + inbound |
| `outbound/` | shared + interfaces + outbound |
| `conversation/` | shared + conversation（不依赖 interfaces/inbound/outbound/pipeline） |
| `pipeline/` | 全部（组合根） |

对话层内部：`graph` / `scheduler` / `role` 两两不依赖，也不依赖 `runtime` / `plugins`；`plugins` 不依赖 `role` / `runtime`；`role/hooks` 不依赖 `plugins` / `graph` / `scheduler` / `runtime`。

## 3. 类型分层

三层插件各有一个 `types.py`，与插件实现分家：types 集中本层跨模块载荷，功能代码只留行为。

| 层 | 插件目录 | 类型文件 | 注册 API / 持有者 |
|---|---|---|---|
| 接口（第一层） | `interfaces/` | `interfaces/types.py` | `InterfaceAPI`（Pipeline 管） |
| 表面（第二层） | `conversation/plugins/`（参考件在 `reference/`） | `conversation/plugins/types.py` | `PluginAPI`（runtime 管） |
| 钩子（第三层） | `conversation/role/hooks/` | `conversation/role/types.py`（与 hooks/ 同级） | `RoleHookAPI`（role 域管） |

规则：

```text
单层专用        → 该层 types.py
内层 + 外层共用  → 外层 types.py（内层 import 外层）
平行层/跨膜数据  → shared/（唯一公共合同）
```

### 3.1 命名约定

- `TurnRequest` 是角色运行时交给调度器的请求；`TurnToken` 是回合身份。
- `StepPhase` 是 epoch/step 相位；`TurnPhase` 是回合内部相位，二者不混用。
- `RoleState` 是基础激活/信箱状态，`TurnState` 是回合执行态，`RoleRuntime` 是动态外壳。
- `PluginViews` 是插件只读视图组合，通过 `PluginAPI.views` 暴露。
- 同名文件只在同义时保留：三层 `types.py` / `api.py`、inbound/outbound `ports.py`；其他同名文件必须差异化（如 `rules.py` vs `priority.py`）。

- `plugins/types.py`：`StepPhase`、`ActivationContext`、`InitiateContext`、`DeliveryResult`、`PluginRoleView`。
- `role/types.py`：`ContextBuild`、`ContextContributor`。
- `interfaces/types.py`：`ActionContext`。
- `shared/` 只放穿过 runtime 膜的数据面与观测事实：`PerceivedEvent` / `InternalEffect` / `RoleResponse` / `Action` / `TurnResult` / 回合事件 / `StartMode`。
- 能力接缝（tool/effect/action）与 provider 消息契约留在 shared；它们被多个平行层使用，不做各层复制。
- 插件实现只引用本层 types 与 shared 契约；不 import 另一插件层的实现。

## 4. 对话层模型

### 4.1 Runtime 装配

`ConversationRuntime` 内部创建：

- `RoleManager`（含 RoleServices 工厂：provider / context builder / store / hooks / events / effects / actions / role_view_provider / tool gateway）；
- `Scheduler`；
- `GraphTopology`（可由外部传入初始边）；
- `GateChain` ×2、`OutputGateway`、`PluginViews`、`PluginHost`、`SignalRouter`；
- `RoleLifecycle`、`ControlPlane`、`RoleInitiative`、`StepEngine`。

Pipeline 只提供构造输入；测试/场景需要观察内部时走 `pipeline.runtime` 调试口。

### 4.2 Step 相位（固定）

```text
ingress → plan → admission → execution → commit → propagation → output → settle
```

- 外部一批信号：ingress/plan；
- 每个被激活角色：admission → execution → commit → output；
- 提交后沿拓扑传播：propagation，进入下一波；
- 无排队/运行：settle。
- 插件只能在相位内增删消息与决策，不能发明新相位；`StepEngine.snapshot()` 可看 phase/epoch/waves。

### 4.3 时间模型

| 标识 | 分配者 | 用途 |
|---|---|---|
| `epoch` | runtime（每个外部批次/传播波） | 排序、计划、观测 |
| `activation` | runtime（每个角色的激活版本） | 回合失效；只淘汰该角色旧回合 |
| `cascade_id` | runtime（每个外部批次） | 级联预算与因果 |
| `seq` | runtime | 消息/回合顺序 |

- graph 不存时间标识；消息信封携带 epoch/seq。
- 回合有效性看 `TurnToken.activation`，不是全局 epoch。
- 同一角色命令串行，跨角色并行。

### 4.4 消息模型

角色之间只传 `GraphMessage`：

```text
Header: source_id / text / seq / epoch / turn_id / cascade_id / visible / activate
Body:
  PerceivedMessage   外部事件 + reply 回执
  SpeechMessage    角色话语
  EffectMessage    InternalEffect（kind/text/reason/data）
```

- 输出不是图消息：`OutputGateway → outbound dispatcher → 游戏`。
- 新增消息类型 = 新增正文类型 + runtime 投递/插件 handler；不改 scheduler 签名。
- 效果参数开放，`InternalEffect.data` 由插件解释。

### 4.5 信箱与重载

- inbox 有序、不覆盖；`InboxPolicy` 决定本回合消费多少。
- 激活消息：IDLE 激活；QUEUED/SPEAKING 覆盖（activation++）。
- 运行中（提交前）原地重载：外层 run 持有调度许可，不重新请求 scheduler。
- 提交后的新激活作为新回合排队。
- **提交点** = 交给 `OutputGateway`（此前已写历史 + effects）；之后只能补偿。

### 4.6 表里边界

- 消息/输入：runtime → RoleRuntime → Role。
- 输出：Role → RoleRuntime → OutputGateway → 游戏。
- 效果：runtime 投递 → 插件 delivery handler → 目标 RoleRuntime.apply_effect → Role（cancel 由 influence 插件直接处理）。
- 控制面：ControlPlane → RoleRuntime → Role；可信效果走 `ControlPlane.apply_trusted_effect`。
- **RoleRuntime 是写 Role 的唯一桥**；runtime 读角色只用只读视图/投影。

## 5. 外部输入与输出

| 类别 | 入口 | 处理 |
|---|---|---|
| 数据面·直接 | `PerceivedEvent(DIRECT_ADDRESS)` | SignalRouter → boundary → epoch → RoleRuntime 准入 → scheduler → Role |
| 数据面·环境 | 其他 `PerceivedEvent` | `llm_worthy=false` 不开回合；否则激活闸门 → react |
| 廉价路径 | `StateUpdate` | 直接写游戏状态，不开回合 |
| 对话层内部 | `SpeechMessage` / `EffectMessage` | runtime 传播：route 插件 → 目标 RoleRuntime / 效果 handler |
| 控制面 | 启动模式/打断/移除/改边（`UpdateEdge`）/卡补丁（`PatchRole`） | SignalRouter 立即交给 ControlPlane，不排队、不经图 |
| 显式发起 | initiate / 可信效果（`apply_internal_effect`） | RoleInitiative / ControlPlane.apply_trusted_effect |
| 输出 | `RuntimeOutput` | OutputGateway → outbound dispatcher → 游戏；空输出（say=null 且无动作）跳过交付 |

### 5.1 信号分类学（2 面 × 3 类）

按生效时机与权威切分，合同见 `shared/inputs.py`：

```text
数据面（排队，经准入，改变角色"知道什么"）
  感知事实 PerceivedEvent ｜ 廉价状态 StateUpdate
控制面（立即生效，不排队，改变"机器怎么跑"）
  结构 open_role/DespawnRole/UpdateEdge ｜ 配置 SetStartMode/PatchRole ｜ 活动 initiate/Interrupt/可信效果
```

- 策略的*实现*是插件代码（装配期注册），永不作为信号传入；游戏只能传*策略选择+参数*。
- `PatchRole.card` 补丁角色卡：标量/列表字段替换，四个 `*_config` 字典合并，未知键忽略；应用后 contributor/插件/队列策略按新卡读取（`Role.patch_card` → `RoleRuntime.apply_patch` 刷新 `QueuePolicy`）。store 只持久化历史与启动模式，卡补丁作用于本次运行的活角色。

### 5.2 紧急度（PerceivedEvent.urgency）

游戏决定一条新输入如何对待目标角色的在途工作；由 runtime 准入解释，role 不知道。常量在 `shared/intent.py`：

| 档 | 语义 | 实现 |
|---|---|---|
| 空（默认） | 按 kind：direct→steer，ambient→drop/wait | 原行为 |
| `abort` | 先打断当前+排队，再开新回合 | interrupt + steer=False/wait |
| `steer` | 保留调度许可，换意图原地重载 | 强制 when_busy=wait |
| `queue` | 等当前回合提交后再开，不重载 | submit(steer=False) |
| `barrier` | 批次级：等在场工作 settle 再开 epoch | SignalRouter `_epoch_lock`（仅 barrier 批次持有） |

- 默认批次**并发**，使新直接输入能原地重载在途回合（steer）；barrier 批次彼此串行、先 `wait_idle`。
- 控制面命令永远立即生效，不进 barrier 锁。

### 5.3 输入适配器（inbound）

引擎事件 → 中性感知由 `inbound/adapters.py` 负责，对话层无感：
- `EngineEvent`：游戏原始事件的中性信封（kind/source_id/text/audience/payload/salience/llm_worthy）。
- `InputAdapter` 协议：`adapt(EngineEvent) -> list[PerceivedEvent]`，一个事件可被 0..N 个角色感知。
- `BroadcastAdapter(resolver, exclude_source=)` + `group_resolver(groups, default)`：区域/组广播参考件；目标由游戏 resolver 决定，**不去重**。
- `direct_event`：单角色直接指向助手。
适配器产物经 `submit_batch` 进入；接真实引擎只需实现 `GameInputPort` + 自定义 `InputAdapter`。

主流程：

```text
外部 submit_batch（一批信号）
  → SignalRouter（控制/状态先执行）
  → boundary.event_received
  → open epoch + cascade
  → EpochPlan
  → StepEngine
  → RoleRuntime 准入（llm_worthy/start_mode/激活闸门）
  → runtime.schedule_turn（TurnRequest → scheduler）
  → RoleRuntime.run → RoleAgent（context → provider → parse → tools）
  → Role.commit_turn
  → runtime 效果/传播 + OutputGateway
  → 下游 RoleRuntime 收消息 + 激活 → 下一波
```

端口：

- `inbound/ports.py` `GameInputPort`：`get_world_state` / `get_role_view` / `apply_state_update`。
- `inbound/adapters.py` `direct_event`：把一次"直接指向角色"的游戏事件转成中性事件。
- `outbound/ports.py` `GameOutputPort.execute`：执行一个中性动作，返回 False 表示游戏侧合理性检查未通过。

角色"知道什么"由游戏决定：游戏把可见知识放进 `get_role_view` 或自定义 contributor。框架不内置信念/记忆存储。

## 6. Pipeline

### 6.1 构造输入

```text
llm_provider / context_builder / role_store / game_input / game_output
可选：tool_registry / tool_gateway / topology / graph_builders /
      max_concurrent_llm_requests / llm_timeout_seconds /
      max_wavefront_steps / max_turns_per_role / max_initiate_per_role
```

Pipeline 创建 EventStream、BoundaryHooks、ActionDispatcher，并把其余输入交给 runtime。

### 6.2 对外表面

- 传话：`submit` / `submit_batch` / `open_role` / `initiate` / `apply_internal_effect` / `wait_idle`
- 观测：`snapshot`
- 插件装配：`make_api`（PluginAPI）、`make_role_hooks_api`（RoleHookAPI）、`interface_api`（InterfaceAPI）
- 信号注册：`register_inbound_handler`
- 调试口：`pipeline.runtime`（显式标注，不用于正常集成）

Pipeline 不实现对话语义，不暴露 roles/topology/scheduler 等活对象；inbound/outbound 变化只影响两端适配器。

## 7. 三层插件

| 层 | 入口 | 持有者 | 类型文件 | 内容 |
|---|---|---|---|---|
| 接口（第一层） | `BoundaryHooks` / `InterfaceAPI` | Pipeline | `interfaces/types.py` | `event_received`、`before_action_dispatch` |
| 表面（第二层） | `PluginHost` / `PluginAPI` | runtime | `conversation/plugins/types.py` | 相位策略、route、delivery、activation、inbox、scheduler、graph、能力 |
| 角色钩子（第三层） | `RoleHooks` / `RoleHookAPI` | role 域 | `conversation/role/types.py` | context/LLM/parse/tool 内部钩子、上下文 contributor |
| 观测 | `EventStream` | 各层共用 | `shared/events.py` | 只读事实 |

### 7.1 PluginAPI 主要注册点

- `register_activation_policy` / `register_initiate_policy`
- `register_route_middleware`（边 + 消息 → 改写/丢弃）
- `register_delivery_handler`（正文类型 → DeliveryResult）
- `register_inbox_policy`
- `register_scheduler_rule`
- `add_edge` / `remove_edge`（注销时撤销）
- `register_graph_builder` / `register_role_runtime_factory`
- `register_tool` / `register_effect` / `register_action`
- `views`：`PluginViews`（roles/topology/runtimes/scheduler/events/clock 只读端口）

### 7.2 RoleHookAPI

- `on_after_context_build` / `on_before_llm_request` / `on_before_parse` / `on_after_parse` / `on_before_tool_call` / `on_after_tool_call`
- `register_contributor`：上下文来源归钩子层，注销随钩子一起撤销。

所有注册返回注销句柄；关闭 API 时逆序撤销。插件不直接改状态，只返回决策或走 runtime 命令。

### 7.3 参考插件（非核心）

`conversation/plugins/reference/`：

- influence：激活权限 / 路由可见性 / cancel / 改图对账；注册 `cancel` effect kind，经通用 `register_reconcile_policy` 对账。
- activation：显著度 + 冷却闸门。
- decision：判断器闸门（激活/主动发起）。
- priority：优先级 / aging。
- group_router：GroupRouter 区域扇出（可选默认插件）。
- audience：定向发言/私聊参考件，route middleware 按 turn_id 过滤受众（核心不内置 audience）。

### 7.4 插件加载器

`pipeline/loader.py`：

- 模块暴露 `setup(api)`，可选 `teardown()`，用 `PLUGIN_KIND` 声明层（默认 `"surface"`，可选 `"role"` / `"interface"`）。
- 两阶段激活：先导入，再按路径排序 setup；单个失败只跳过该插件。
- 每个插件独占一个 API，注销账本随插件关闭。
- 热重载、依赖声明、沙箱暂不做。

## 8. Role 域

```text
Role（门面）           card / profile / history / services / effects / actions
RoleAgent（回合引擎）   context → provider → parse → tools
叶子                    context / provider / store / hooks / effects
管理                    RoleManager（open/close/save，从存档恢复历史）
```

- `Role` 只负责"我是谁、我说过什么"：静态卡/档案 + 历史 + 启动模式 + 最近活跃时间。
- 默认 contributor：系统指令 / 世界观 / 角色卡 / 秘密 / 静态目标 / 对话历史 / 游戏视图。
- `provider/`：MockProvider、OpenAICompatProvider、RetryingProvider（错误分类 + 指数退避）。
- `store/`：RoleStore 协议 + JsonRoleStore（历史 + start_mode）。
- 记忆/检索/摘要等不内置：用 hooks/contributor 扩展。
- `RoleRuntime` 持有激活三态、inbox、phase、task、reload/abort；是写 Role 的唯一桥。

## 9. 目录结构

```text
npc_agent/
  __init__.py            版本与总览
  shared/                跨膜中立契约（数据面 + 观测）
  interfaces/            boundary.py / api.py / types.py
  inbound/               ports.py / adapters.py（InputAdapter/EngineEvent/BroadcastAdapter/direct_event）
  outbound/              dispatcher.py / ports.py
  pipeline/              core.py / loader.py

  conversation/
    protocols.py         跨模块叶子协议（ContextRolePort/RoleHooksPort/TurnHost/RoleViewProvider）
    graph/
      edges.py / topology.py / messages.py
    scheduler/
      request.py / rules.py / queue.py / lane.py / turn_scheduler.py / scheduler.py
    runtime/
      runtime.py / signals.py / epoch.py / plan.py / step.py
      role_state.py / role_runtime.py / turn_state.py / turn_runner.py
      plugin_views.py / inbox.py / output_gateway.py / control.py / initiative.py / lifecycle.py
    plugins/
      types.py / host.py / api.py / gates.py / tool_registry.py / projection.py
      reference/         activation / audience / decision / group_router / influence / priority
    role/
      types.py           ContextBuild / ContextContributor（与 hooks/ 同级）
      card.py / profile.py / policies.py / view.py / role.py / services.py
      agent.py / agent_loop.py / effect_registry.py / manager.py
      hooks/             api.py / role_hooks.py
      context/           builder.py / contributors.py / trigger.py
      provider/          base.py / mock.py / openai_compat.py / retry.py
      store/             contracts.py / json_store.py

  content.py / observability.py / text_game.py   （参考件，可替换）
  observability_plan.py  记录点设计清单（纯注释，未导入；P0 已实现）

content/
  world.json
  roles/*.json
scenarios/              dialogue / director / memory / proactive / village / wavefront
extensions/             example_hooks / role_guard / group_router_plugin / priority_scheduler
tests/                  20 个测试文件（含 test_architecture.py）
```

## 10. 内容格式

`content/roles/*.json`：

- `activation` / `influence` 配置装进 `RoleCard.plugin_config`，由参考插件读取，核心不解释。
- `queue` 只配置容量/合并/TTL/忙时策略；顺序由 scheduler rule 决定。
- `context` 配置历史窗口/来源开关；`tools` 配置工具白名单。
- 效果 kind 由 EffectRegistry 决定（默认空；influence 注册 `cancel`）；专属参数走 `InternalEffect.data`。
- 参考动作 `emote` / `move_to` 在 `shared/actions.py`，由装配方注册进 ActionRegistry（默认空）。

## 11. 常见扩展路径

| 想加什么 | 改哪里 |
|---|---|
| 新游戏输入适配 | `inbound/` 新增适配器 → `PerceivedEvent`；不动 conversation |
| 新游戏输出适配 | 实现 `GameOutputPort`；动作闸门由 outbound dispatcher 统一处理 |
| 新插件策略 | `PluginAPI` 注册 activation/initiate/route/delivery/inbox/scheduler |
| 新角色上下文来源 | `RoleHookAPI.register_contributor` + `role/types.py` 的 ContextContributor |
| 新模型/存储 | 实现 `LLMProvider` / `RoleStore`，由 Pipeline 注入 |
| 新消息类型 | 新增正文类型 + runtime 投递/插件 handler；不改 scheduler |
| 新调度策略 | 注册 scheduler rule，只改队列顺序 |
| 新角色能力 | tool/effect/action 注册表（默认空），仍在 role 内执行 |
| 新记忆/检索/摘要 | hooks/contributor 扩展；不要往 role 核心塞 mind 字段 |

## 12. 运行与验证

```bash
python -m unittest discover -s tests -t .
python -m scenarios.run_all
python demo.py
python demo.py --extension extensions/example_hooks.py
python demo.py --extension extensions/role_guard.py
python demo.py --extension extensions/group_router_plugin.py
python demo.py --extension extensions/priority_scheduler.py
python demo.py --provider openai
```

真实模型使用环境变量 `NPC_LLM_BASE_URL` / `NPC_LLM_API_KEY` / `NPC_LLM_MODEL`，不要硬编码密钥。

当前基线（0.32.0，2026-11-19）：121 tests OK、6/6 scenarios、demo + 4 extensions 冒烟通过。改动后至少跑单测 + 场景；改 import 关系必须跑 `tests/test_architecture.py`。

## 13. 已知边界与待办

### P1（框架级，已全部收口）

1. ~~输入适配器协议 + 参考广播适配器~~ 已落地：`inbound/adapters.py` 的 `InputAdapter` 协议 + `EngineEvent` + `BroadcastAdapter` + `group_resolver`；demo `/notice` 与 village 场景改用；`tests/test_input_adapter.py` 契约测试。
2. ~~steer 槽只留最后一条意图~~ 已改为累积多意图，重载时 `_merge_steer_intents` 合并，同批次多条直接输入不丢失。
3. ~~定向发言/私聊~~ 参考件 `reference/audience.py`（route middleware 按 turn_id 过滤受众）；核心仍不内置 audience。
4. ~~提交后 despawn 补偿~~ `CompensationNeeded(kind="despawn_postcommit")` 事实已发。
5. ~~输出失败/工具副作用补偿~~ 统一补偿合同 `CompensationNeeded`（output_failed / tool_side_effect）；`ToolResult.side_effect` 标志；核心只发事实，游戏/插件订阅补偿。
6. ~~通用改边对账~~ `PluginAPI.register_reconcile_policy` + `TargetsReconciled` 事件；influence 改用通用策略。
7. ~~step 相位观测事件~~ P0 因果链事件已补（见 `observability_plan.py` [已实现] 标注）。

**已知限制**：并发非 barrier 批次仍会各自 `open_cascade` 重置预算计数；需要严格预算核算时用 barrier 档串行化。卡补丁（PatchRole）作用于活角色，store 不持久化卡（只存历史+启动模式）。

### P2（后续具体功能 + 下手点）

框架接缝已就绪，以下都是**填功能**，不需再动框架分层：

| 功能 | 下手接缝 |
|---|---|
| 记忆/检索/摘要/信念衰减 | `RoleHookAPI.register_contributor` + `role/types.py` ContextContributor；长期记忆由插件维护，核心不内置 |
| 心情/关系/动态目标 | 游戏权威 → `get_role_view`；或插件 contributor；不透明内容走 PatchRole.plugin_config |
| 按 token 裁剪上下文 | contributor 内裁剪 / `on_after_context_build` 钩子；ContextPolicy.max_prompt_chars 已留参数 |
| 流式输出到游戏 | 实现流式 `OutputSink`（OutputGateway 已发 OutputQueued 预备）；改 outbound，不动对话层 |
| 多场景/多拓扑/场景预算 | 多 Pipeline/runtime 实例或拓扑切换；scheduler 预算参数已可配 |
| 拓扑/信箱持久化 | 仿 `RoleStore` 协议加 TopologyStore；inbox 是瞬时态，持久化需先定义恢复语义 |
| 真实模型验证 | `OpenAICompatProvider` + 环境变量 NPC_LLM_*；RetryingProvider 已分类重试 |
| 插件热重载/依赖/沙箱 | `pipeline/loader.py` 两阶段激活已就位；在其上加 reload/依赖解析 |
| 细粒度观测（P1/P2 点） | `observability_plan.py` 剩余 [缺口]/[可选] 项，补事件类 + emit |

## 14. 给下一次会话的接手清单

### 阅读顺序

1. 本文件（现状、规则、边界）。
2. `WAVEFRONT_DESIGN.md`（runtime/拓扑/波前的深入设计）。
3. `npc_agent/pipeline/core.py`（组合根表面）。
4. `npc_agent/conversation/runtime/runtime.py`（装配与协调）。
5. 需要改的域：`graph/` / `scheduler/` / `role/` / `plugins/`。

### 动手前检查

- 先跑 `python -m unittest discover -s tests -t .` 与 `python -m scenarios.run_all`，确认基线。
- 任何 import 关系调整后跑 `tests/test_architecture.py`。
- 修改跨膜类型（shared）或插件注册 API 前，先评估所有层的连带影响。
- 不把记忆/信念/关系/心情等语义重新塞回 role 核心；走 hooks/contributor。
- 不引入向后兼容层；直接改到最新设计并同步 demo/scenarios/tests/docs。
- 真实模型密钥只走环境变量。

### 当前提交状态

0.32.0 是当前基线；0.28 → 0.32 的演进（新目录、旧模块替换、命名统一）已进入版本库。后续会话以最新提交与本文件为准。

### 推荐的第一项工作

框架级边界与机制已收口（P1 全清），不再有"稳定但缺失"的框架缺口。下一步是**按第 13 节 P2 下手点填具体功能**：优先记忆/检索 contributor 与真实模型验证（接 `OpenAICompatProvider`），或按游戏需要实现流式 OutputSink / 引擎适配器。这些都只在扩展接缝上加东西，不需再动对话层分层。
