# Runtime、静态拓扑与波前调度（当前实现）

> 基线：0.29.0 ｜ 项目总览、目录与待办以 `AGENTS.md` 为准。

## 1. 一句模型

**pipeline 只组合前后两端并传话；runtime 是唯一的外部膜和协调者，并在内部装配 graph/scheduler/role；scheduler 只发资源许可；role 是持久领域；表面插件目录在 conversation/plugins，实例由 runtime 持有。**

```text
游戏
  ↕ submit_batch（一组信号）/ RuntimeOutput
runtime（唯一膜 + epoch/step + 插件相位 + 传播/输出）
  ├─ graph：members + edges + messages（无状态、无时间、无插件）
  ├─ scheduler：queue/lane/budget/LLM slots（不 import role/graph/runtime）
  └─ role：history/profile/agent loop（静态信息+历史，不 import graph/scheduler/runtime）

角色动态状态：runtime.RoleRuntime（激活/inbox/phase/task/reload）
角色持久状态：role.Role（历史/档案；记忆由 hooks/contributor 扩展）
唯一写桥：RoleRuntime
```

## 2. 时间模型

| 标识 | 谁分配 | 用途 |
|---|---|---|
| `epoch` | runtime 每个外部批次/传播波 | 计划、消息排序、观测 |
| `activation` | runtime 每个角色的激活版本 | 回合失效；只淘汰该角色旧回合 |
| `cascade_id` | runtime 每个外部批次 | 级联预算与因果 |
| `seq` | runtime | 消息/回合顺序 |

- graph 不存任何时间标识；`GraphMessage` 信封携带 epoch/seq。
- 全局 epoch 不能直接淘汰回合；`TurnToken.activation` 才是回合版本。
- 同一角色命令串行，跨角色并行。

## 3. 消息模型

角色之间只传 `GraphMessage`：

```text
Header: source_id / text / seq / epoch / turn_id / cascade_id / visible / activate
Body:
  PerceivedMessage   外部事件 + reply 回执
  SpeechMessage    角色话语
  EffectMessage    InternalEffect（含开放参数 data）
```

- 输出不是图消息，由 `OutputGateway` 直接交给游戏。
- 新增信息类型 = 新增正文类型 + runtime delivery handler；不修改 scheduler 签名。
- 效果参数开放：`InternalEffect.data` 由插件提取；核心不写死专属字段。

## 4. 一个 epoch 的固定相位

```text
ingress → plan → admission → execution → commit → propagation → output → settle
```

- 外部一批信号：`ingress/plan`；
- 每个被激活角色：`admission → execution → commit → output`；
- 提交后沿静态拓扑传播：`propagation`，进入下一波（epoch++）；
- 无排队/运行：`settle`。
- 相位名固定；波次数由实际激活/传播决定，插件只能在相位内增删工作，不能发明新相位。
- `StepEngine.snapshot()` 可查看 phase/epoch/waves。

## 5. 外部输入与输出

```text
外部 submit_batch（一批信号）
  → SignalRouter：控制/状态先执行
  → boundary.event_received
  → open epoch + cascade
  → EpochPlan
  → StepEngine
  → RoleRuntime 准入（llm_worthy/start_mode/激活闸门）
  → runtime.schedule_turn（TurnRequest → scheduler）
  → RoleRuntime.run → Role（context/provider/parse/tools）
  → Role.commit_turn
  → runtime 效果/传播 + OutputGateway
  → 下游 RoleRuntime 收消息 + 激活 → 下一波
```

- 外部不直接调用 graph/scheduler/role；只依赖 runtime 端口。
- 控制面（启动模式/打断/移除/改边/可信效果）不排队、不经图。
- 廉价路径（StateUpdate）不开回合；llm_worthy=false 的感知也不开回合。
- 角色知识由游戏经 get_role_view / contributor 提供，核心不存信念。

## 6. 传播与信箱

- 边只表示 source → target；默认没有边。
- runtime 沿 topology 出边投递；route 插件可改写/丢弃/设置激活。
- 通配边展开为当前成员；不造幽灵角色。
- inbox 有序、不覆盖；InboxPolicy 决定本回合消费多少。
- 激活消息：IDLE 激活；QUEUED/SPEAKING 覆盖（activation++）。
- 运行中（提交前）原地重载：外层 run 持有调度许可，内层 API 可断，不重新请求 scheduler。
- 提交点 = 交给 OutputGateway（此前已写历史 + effects）；之后只能补偿。

## 7. 调度器

- 每角色 `TurnQueue` + lane；默认 FIFO。
- runtime 造 `TurnRequest`，scheduler 裁决接受/排队/拒绝。
- 传播回合受级联步数预算 + 每角色配额约束。
- scheduler 不读角色运行时的 phase/token/lock；runtime 自己持有取消与重载。
- scheduler 只调用 runtime 传入的 executor，不 import role/graph/runtime。

## 8. 插件模型

```text
interfaces/             第一层：BoundaryHooks / InterfaceAPI（Pipeline 管）
  types.py              ActionContext
conversation/plugins/   第二层：PluginHost / PluginAPI（runtime 持有实例）
  types.py              StepPhase / ActivationContext / InitiateContext / DeliveryResult
  host.py               注册表、冲突、注销、相位调用
  gates.py              GateChain（策略链行为）
  reference/            activation / audience / decision / group_router / influence / priority
role/                   第三层所在层：RoleHooks / RoleHookAPI（role 域管）
  types.py              ContextBuild / ContextContributor（与 hooks/ 同级）
  hooks/                钩子总线与 API 实现
```

`PluginAPI` 注册点：

- activation/initiate policy；
- route middleware（边 + 消息）；
- delivery handler（正文类型）；
- inbox policy；
- scheduler rule；
- add_edge / remove_edge；
- graph builder / role runtime factory；
- tool / effect / action；
- `views`：PluginViews（roles/topology/runtimes/scheduler/clock/events）。

`RoleHookAPI` 提供角色内部钩子与 `register_contributor`（上下文来源归钩子层）。

注册返回注销句柄，`PluginAPI.close()` 逆序撤销。插件读全局，写走 runtime 决策/命令。

## 9. 类型分层

```text
单层专用          → 该层 types.py
内层 + 外层共用    → 外层 types.py（内层 import 外层）
平行层/跨膜数据    → shared/（唯一公共合同）
```

- 三层各一份：`interfaces/types.py`、`conversation/plugins/types.py`、`conversation/role/types.py`（与 hooks/ 同级），只放本层跨模块载荷，行为代码留在原模块。
- `shared/` 只放穿过 runtime 膜的数据面与观测事实：PerceivedEvent / InternalEffect / RoleResponse / Action / TurnResult / 回合事件 / StartMode。
- 能力接缝（tool/effect/action）与 provider 消息契约留在 shared：它们被多个平行层使用，拆成两份会制造映射代码。
- 插件不 import 另一插件层的实现；只按需引用本层协议或 shared 契约（如 activation 用本层 PluginRoleView，不 import role）。

## 10. 不变量

1. graph/scheduler/role 之间不 import、不直接调用；runtime 是唯一同时认识三方的地方。
2. RoleRuntime 是写 Role 的唯一桥；runtime 读角色只用只读视图。
3. 时间标识只存在于 runtime 和消息/令牌，不在 graph。
4. 提交点之后不回溯、不回滚，只能补偿。
5. 插件不能绕过 runtime 直接改角色历史或调度器队列。
6. 类型只在允许的方向流动：内层专用不上浮，平行层共用走 shared；由 `tests/test_architecture.py` 回归。
