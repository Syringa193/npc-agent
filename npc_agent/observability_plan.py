# 观测/记录点设计清单（占位文件，未被任何模块导入，不含可执行代码）。
#
# 用途：把"处理流程中每一步在哪里记录"一次性想清楚，实现时按此清单补
#       类型化事件（shared/turn.py）并在对应位置 emit，而不是在各处散写
#       日志调用。后续改项目时只维护这张表 + 事件定义，不改业务代码风格。
#
# 约定：
#   - 观测只走 EventStream（只读事实），干预走 gate/transform，两类不混。
#   - [已有] = shared/turn.py 已有对应事件，实现时确认 emit 位置即可。
#   - [已实现] = 0.30.0~0.31.0 已新增事件类并在标注位置 emit。
#   - [缺口] = 目前没有事件，需要新增事件类 + 在标注位置 emit。
#   - [可选] = 细粒度调试用，默认不实现，需要时再开。
#   - 位置标注到 模块:函数/方法，便于直接定位。
#
# 现有事件订阅参考件：observability.py 的 JsonlEventLog（订阅 TURN_EVENTS）。
# 新增事件只要加入 TurnEvent 联合类型，JsonlEventLog 自动覆盖，无需改它。

# ===========================================================================
# A. 边界 / 信号入口
#    pipeline/core.py:submit/submit_batch -> runtime/signals.py:submit_batch
# ===========================================================================
# A1 收到外部批次
#    位置: signals.py:SignalRouter.submit_batch 入口
#    触发: 每次 submit/submit_batch
#    记录: 批次大小、信号类型分布、批次 urgency（若新增）
#    事件: BatchReceived [已实现]
#
# A2 控制面命令执行（立即生效，不排队）
#    SetStartMode  位置: control.py:ControlPlane.set_start_mode   [已有 StartModeChanged]
#    Interrupt     位置: control.py:ControlPlane.interrupt        [已实现 InterruptRequested]
#                  说明: 现有 TurnCanceled/TurnAborted 只覆盖"后果"，
#                        缺一条"游戏下达了打断命令"的因事件。
#    DespawnRole   位置: control.py:ControlPlane.despawn          [已有 RoleDespawned]
#    UpdateEdge    位置: control.py:ControlPlane.update_edge      [已有 EdgeChanged]
#    PatchRole     位置: control.py:ControlPlane.patch_role        [已实现 RolePatched]
#
# A3 廉价状态路径
#    位置: signals.py:SignalRouter._apply_state_update
#    触发: StateUpdate 交给 game_input.apply_state_update
#    事件: StateUpdated [已实现]（记录 updates 的 key 集合，不记敏感值）
#
# A4 输入边界闸门否决
#    位置: signals.py:submit_batch 中 boundary.event_received 返回 False
#    [已有 TurnVetoed]
#
# A5 未知信号类型
#    位置: signals.py:submit_batch 中 handler is None 分支（当前 log.warning）
#    事件: SignalUnknown [缺口]
#
# A6 自定义入站处理器注册
#    位置: runtime.py:register_inbound_handler / signals.py:register_handler
#    事件: InboundHandlerRegistered [可选]

# ===========================================================================
# B. 时间 / 计划 / 相位
#    runtime/epoch.py, runtime/plan.py, runtime/step.py
# ===========================================================================
# B1 级联开启
#    位置: runtime.py:open_cascade
#    [已有 CascadeOpened]
#
# B2 epoch 推进（传播波）
#    位置: step.py:StepEngine.next_wave
#    事件: WaveStarted [已实现]（epoch、waves、cascade_id）
#
# B3 全局相位标签切换
#    位置: step.py:StepEngine.begin
#    事件: PhaseChanged [缺口]
#    注意: 这是粗粒度观测标签，跨角色并发下是 last-writer-wins，
#          只用于定位，不代表执行顺序；真正的完整性骨架是 TurnPhase。
#
# B4 执行计划生成
#    位置: signals.py:submit_batch 构造 EpochPlan 处
#    事件: PlanBuilt [已实现]（deliveries 数量、目标 role 列表）
#
# B5 批次屏障（若新增批次串行锁）
#    位置: signals.py:submit_batch 获取/释放锁处
#    事件: BatchBarrier [缺口]（wait/acquire/release，等待时长）

# ===========================================================================
# C. 准入 / 信箱 / 重载
#    runtime/role_runtime.py, runtime/role_state.py, runtime/inbox.py, plugins/gates.py
# ===========================================================================
# C1 启动准入裁决（llm_worthy / start_mode / 激活闸门）
#    位置: role_runtime.py:RoleRuntime._admit
#    [已有 TurnAdmitted]（admitted + reason + priority）
#
# C2 激活闸门链逐插件裁决
#    位置: plugins/gates.py:GateChain.gate
#    事件: GateDecision [可选]（哪个插件放行/否决，细粒度调试）
#
# C3 信箱收到消息
#    位置: role_runtime.py:RoleRuntime.receive / role_state.py:RoleState.receive
#    事件: MessageReceived [已实现]
#    说明: WavefrontPropagated 只覆盖"角色间传播"，外部 inbound 投递、
#          效果消息入箱目前没有入箱事件。
#
# C4 信箱消费 / 合并
#    位置: role_state.py:RoleState.consume_inbox + inbox.py:InboxPolicy
#    事件: InboxConsumed [已实现]（消费条数、合并后意图摘要）
#
# C5 steer 槽写入 / 原地重载
#    位置: role_runtime.py:submit（steer 分支）/ run（reload 分支）/ _reload_request
#    事件: TurnSteered / TurnReloaded [已实现]
#    说明: 当前只有 TurnAborted(reason=superseded)，缺"换意图重跑"的正面事件。

# ===========================================================================
# D. 调度 / 预算 / 资源
#    scheduler/scheduler.py, turn_scheduler.py, queue.py, lane.py
# ===========================================================================
# D1 级联预算 / 每角色配额丢弃
#    位置: scheduler.py:Scheduler.schedule（propagated 分支）
#    [已有 EventDropped]（reason=budget / speaker_quota）
#
# D2 忙时丢弃 / 资源满
#    位置: turn_scheduler.py:TurnScheduler.schedule（when_busy=drop 分支）
#    [已有 EventDropped]（reason=busy / queued / budget）
#
# D3 入队 / 排序 / 合并 / 溢出
#    位置: turn_scheduler.py:schedule + queue.py:TurnQueue.enqueue
#    [已有 TurnQueued] / [已有 TurnCanceled]（coalesced / queue_overflow）
#
# D4 排队 TTL 过期
#    位置: turn_scheduler.py:_drain 中 expire_queued
#    [已有 TurnCanceled]（expired）
#
# D5 lane 等待 / 推进
#    位置: turn_scheduler.py:_drain 中 lane.wait / _release_entry
#    事件: LaneWait [可选]
#
# D6 LLM 并发槽等待 / 占用
#    位置: scheduler.py:Scheduler.llm_slot
#    事件: LLMSlotAcquired [缺口]（等待时长；metrics 已有 llm_wait_ms 但无事件）
#
# D7 调度规则替换
#    位置: scheduler.py:Scheduler.set_rule / turn_scheduler.py:set_rule
#    事件: SchedulerRuleChanged [缺口]

# ===========================================================================
# E. 回合执行（思考）
#    role/agent.py, agent_loop.py, context/builder.py, provider/*
# ===========================================================================
# E1 回合开始
#    位置: role/agent.py:RoleAgent.run 入口
#    [已有 TurnStarted]
#
# E2 上下文组装完成
#    位置: context/builder.py:ContextBuilder.build
#    [已有 ContextBuilt]（blocks hash/字数，前缀缓存观测窗口）
#
# E3 每个 contributor 渲染
#    位置: context/builder.py 遍历 contributor 处
#    事件: ContributorRendered [可选]（source、tier、字数，调试缓存命中）
#
# E4 游戏视图拉取
#    位置: role/services.py:role_view_provider 调用处（get_role_view）
#    事件: RoleViewPulled [可选]
#
# E5 LLM 请求发出
#    位置: provider/openai_compat.py / provider/base.py 请求前
#    事件: LLMRequestSent [缺口]（model、关键参数；响应已有 LLMResponseReceived）
#
# E6 provider 重试逐次尝试
#    位置: provider/retry.py:RetryingProvider
#    事件: ProviderRetry [缺口]（attempt、错误分类、退避时长）
#
# E7 解析 + after_parse 转换完成
#    位置: role/agent_loop.py 解析处
#    [已有 ResponseParsed]
#
# E8 降级台词启用
#    位置: role/agent_loop.py 降级分支
#    [已有 FallbackUsed]（provider_error/timeout/parse_error/tools_*/tool_round_limit）
#
# E9 工具调用 / 完成 / 拒绝
#    位置: role/agent_loop.py 工具循环
#    [已有 ToolInvoked / ToolCompleted / ToolRejected]
#
# E10 工具循环轮次
#    位置: role/agent_loop.py 每轮回填
#    事件: ToolRound [可选]
#
# E11 token 失效 / abort 检查抛错
#    位置: turn_state.py:raise_if_token_invalid / raise_if_aborted
#    [已有 TurnAborted]（由调度器 _abort 发出，含 phase/reason）

# ===========================================================================
# F. 提交 / 效果 / 传播
#    runtime/turn_runner.py, role/role.py, runtime/runtime.py, plugins/host.py
# ===========================================================================
# F1 写历史（提交点开始）
#    位置: turn_runner.py:execute 中 role.commit_turn
#    事件: HistoryCommitted [已实现]（提交点本身的事件）
#
# F2 内部效果投递 / 应用 / 拒绝
#    位置: runtime.py:deliver_effect + plugins/host.py:deliver
#    [已有 InternalEffectApplied / InternalEffectRejected]
#
# F3 话语沿边传播
#    位置: runtime.py:propagate_speech
#    [已有 WavefrontPropagated]
#
# F4 route middleware 改写 / 丢弃
#    位置: runtime.py:propagate_speech 中 plugins.route 返回 None / 改写
#    事件: MessageRouted / MessageDroppedByRoute [已实现]
#    说明: 当前 routed is None 静默跳过，无观测。
#
# F5 delivery handler 裁决
#    位置: plugins/host.py:deliver
#    事件: DeliveryHandled [可选]（keep/activate/applied）
#
# F6 角色存档
#    位置: role/role.py:save -> store.save
#    事件: RoleSaved [可选]

# ===========================================================================
# G. 输出 / 交付
#    runtime/output_gateway.py, outbound/dispatcher.py
# ===========================================================================
# G1 输出排队
#    位置: output_gateway.py:OutputGateway.dispatch 入口
#    [已有 OutputQueued]
#
# G2 空输出跳过（若新增 say=None 且 actions=[] 时跳过交付）
#    位置: output_gateway.py:dispatch / dispatcher.py:dispatch
#    事件: OutputSkipped [已实现]（区分"沉默"与"被抑制"）
#
# G3 动作闸门否决
#    位置: dispatcher.py:ActionDispatcher.dispatch（boundary 返回 False）
#    [已有 ActionRejected]（by=gate）
#
# G4 游戏执行 / 游戏侧拒绝
#    位置: dispatcher.py:dispatch（game_output.execute 返回 True/False）
#    [已有 ActionExecuted / ActionRejected]（by=game）
#
# G5 交付成功 / 失败
#    位置: output_gateway.py:dispatch
#    [已有 OutputDispatched / OutputDispatchFailed]
#
# G6 回合完成
#    位置: output_gateway.py:dispatch 末尾
#    [已有 TurnCompleted]
#
# G7 回合指标
#    位置: turn_runner.py:_emit_metrics
#    [已有 TurnMetrics]（阶段耗时、上下文规模、provider usage）

# ===========================================================================
# H. 生命周期 / 装配
#    runtime/lifecycle.py, role/manager.py, plugins/host.py, pipeline/loader.py
# ===========================================================================
# H1 角色打开
#    位置: lifecycle.py:RoleLifecycle.open
#    [已有 RoleSpawned]
#
# H2 角色移除
#    位置: lifecycle.py:RoleLifecycle.remove
#    [已有 RoleDespawned]
#
# H3 从存档恢复历史
#    位置: role/manager.py:RoleManager.open（读 store）
#    事件: RoleRestored [可选]（恢复条数）
#
# H4 插件加载 / 卸载 / 失败跳过
#    位置: pipeline/loader.py 两阶段激活
#    事件: PluginLoaded / PluginFailed / PluginUnloaded [缺口]
#
# H5 注册点增删（边/工具/效果/动作/闸门/contributor）
#    位置: plugins/api.py 各 register_* / role/hooks/api.py
#    事件: RegistrationChanged [可选]

# ===========================================================================
# I. 收敛
#    runtime/runtime.py:wait_idle, runtime/step.py
# ===========================================================================
# I1 epoch 收敛
#    位置: step.py:StepEngine.run_plan 末尾（SETTLE）
#    事件: EpochSettled [已实现]（epoch、cascade_id、waves 数）
#
# I2 wait_idle 循环
#    位置: runtime.py:wait_idle
#    事件: IdleWait [可选]（循环轮次，诊断不收敛）

# ===========================================================================
# 实现状态（0.32.0）：
#   P0 已全部实现：A1 A2(InterruptRequested/RolePatched) A3 B2 B4 C3 C4 C5
#                  F1 F4 G2 I1（见上方 [已实现] 标注）。
#   框架收口新增：TargetsReconciled（control.reconcile_targets，通用改边对账）、
#                  CompensationNeeded（output_gateway.py 交付失败 / control.despawn 提交中移除 /
#                  agent_loop 带副作用工具中止；kind=output_failed/despawn_postcommit/tool_side_effect）。
#   P1 待实现：A5 B3(PhaseChanged) D6 D7 E5 E6 H4。
#   P2 待实现：所有 [可选] 项。
# ===========================================================================