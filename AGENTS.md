# npc-agent 项目指南 / 交接

## 这个项目是什么

用户正在**学习 agent 架构**，方法是研读两个开源项目（badlogic 的 pi-agent，TypeScript；AstrBot，Python）的主循环与钩子/插件设计，提炼优点，用来设计自己的**游戏 NPC 对话 agent 系统**。重点始终是"框架怎么设计才可扩展"，不是某个功能的具体实现——用户的问题域与那两个项目不同，不要陷进功能细节。

当前阶段：骨架 + 主循环已成型，刚完成三层目录重组。后续在此基础上迭代。

## 架构与关键决策（含理由，别只看代码猜）

顶层 = 三层 + 一个共享文件夹，目的是**定清各自能力边界与分工，内部可改但不干涉对方**：

- `shared/` 层间共享：中性契约（events/actions/messages/context）+ 回合观测（turn）+ 钩子总线（hooks）。依赖方向恒为 `inbound/conversation/outbound -> shared`，绝不反向。
- `inbound/` 输入层：适配外界游戏、读状态、输入校验、廉价路径分流。**具体游戏适配暂缓**，目前只有 `GameInputPort` 协议。
- `conversation/` 会话层：对外是"一个 NPC 的一次对话"，对内保住三条缝——`context`(组装)/`agent`(循环)/`provider`(api) 各自可替换、可独立测试。`session/` 是有状态外壳（历史/锁/阶段），`types/` 放真正层内的定义（CharacterCard、ContextBuild）。
- `outbound/` 输出层：不可信输出校验 + 中性动作转游戏行为。`GameOutputPort` + dispatcher。
- 根模块 `pipeline.py` 是编排根，**唯一允许同时依赖三层的地方**；`content.py` 内容加载；`game.py` TextGame 参考引擎（同时实现输入/输出协议，可替换）。

为什么这样分：用户明确提出"三层只是最粗略分层，白名单/合理性校验等是更深的内部分层；分三层是为确认能力范围与分工，方便内部修改"。会话层"合并 session+agent+api"是**概念合并**，内部三条缝不能抹掉（provider 可换云端/本地、loop 无状态可测、session 有状态）。

其它定下来的原则：

- **前缀缓存优化**：上下文按稳定性排序（稳定在前、易变在后），历史只追加不重写，玩家输入与游戏状态快照永远在尾部，序列化必须确定性。一个字节变化会击穿其后缓存。`StabilityTier`：STATIC/SLOW(预留)/APPEND_ONLY/VOLATILE。
- **钩子三语义**（借鉴 pi 的教训）：observe 观察 fail-open（异常吞掉记日志）；transform 转换链式（返回 None=不改，返回对象=替换，异常跳过）；gate 闸门 fail-closed（返回 False 或异常都否决）。执行顺序=注册顺序，无数值优先级。
- **事件流是唯一观测面**：类型化事件（shared/turn.py，每个带 ClassVar name）只读、经 `hooks.emit`/`on_event` 订阅；想改内容必须走 transform/gate 修改点，两类通道不混用。
- **回合状态机**（存 session.phase）：IDLE→BUILDING_CONTEXT→REQUESTING_LLM→PARSING→DISPATCHING→COMPLETED；入口闸门否决→VETOED；任意阶段中止→ABORTED。**降级不是状态**：LLM 失败/输出不合法发 FallbackUsed 事件，回合照常 COMPLETED（游戏对话不能卡死）。
- **中止**：协作 `session.abort()` 在阶段边界 check_abort 抛错，标志消费式清除；硬打断用 asyncio 任务取消（CancelledError 向上传播不吞）。
- **不可信输出**：LLM 输出永远不能绕过检查驱动游戏——fail-closed 解析 + 动作白名单（LLM_ACTION_TYPES 是唯一事实源，提示词格式由它生成）+ 动作闸门 + 游戏侧合理性检查。
- **并发**：每 NPC 一把锁串行（后句依赖前句），跨 NPC 各自持锁、调用方 asyncio.gather 并行（互不影响的反应）。
- **内容与代码分离**：世界观/角色卡是 content/ 下的 JSON，策划直接改；改行为才写扩展。
- **历史归属游戏存档侧**，每次组装；云端 LLM 默认，本地作为可换选项（用户本地有 qwen3-4b / qwen3-1.7b 供便宜测试）。

## 修改点（插件能改哪里）

| 点 | 类型 | 载荷 |
|---|---|---|
| event_received | gate | PlayerSpoke |
| after_context_build | transform | ContextBuild |
| before_llm_request | transform | LLMRequest |
| before_parse | transform | str（原始输出，清洗脏格式如 markdown 围栏）|
| after_parse | transform | NpcResponse（改 say/actions，同时影响历史与行为）|
| before_action_dispatch | gate | (npc_id, Action) |

扩展约定：模块暴露 `setup(hooks)`，demo 用 `--extension` 加载（见 extensions/example_hooks.py）。完整插件加载器（扫描目录/两阶段提交/热重载）尚未做。

## 约定

- 绝对导入（`from npc_agent.shared...`），让"谁依赖哪一层"一眼可见。
- 中文 docstring；默认不写行内注释，只在 WHY 不明显时写。
- 命名求可读、不冗余；功能变了就不必照搬旧名或 pi 的名。
- 闸门 fail-closed、观察 fail-open，别破坏。

## 运行与测试

```bash
# 测试（项目根目录，全离线不花钱）
python -m unittest discover -s tests -t .

# demo（MockProvider 离线替身）
python demo.py --extension extensions/example_hooks.py
# 真实模型：环境变量 NPC_LLM_BASE_URL / NPC_LLM_API_KEY / NPC_LLM_MODEL
python demo.py --provider openai
# 本地 Ollama 例：base_url=http://localhost:11434/v1 api_key=ollama model=qwen3:4b
```

环境注意：用户 NO_PROXY 含 `[::1]` 等 IPv6 写法，openai 的 httpx 构造会失败；OpenAICompatProvider 已有 `trust_env=False` 兜底并重试。

## 当前进度

- 骨架 + 中性契约 + 上下文组装 + 会话/存档 + 动作分发 + demo + 测试：完成。
- 主循环状态机 + 类型化事件流 + 6 个修改点 + 协作中止：完成。
- 三层目录重组（shared/inbound/conversation/outbound + 编排根）：完成，19 测试全绿。

## 暂缓 / 待办（用户明确留到后面）

- 外界游戏适配、各家 api 适配细节（用户说"留到最后"）。
- 流式输出 / 重试（provider 层职责）。
- 工具内循环（agent/loop.py 已留插入点，tools 目前为空）。
- 能力注册 + 插件加载器（两阶段提交、热重载）。
- 知识边界过滤（GameStateSnapshot contributor 是改点）、历史压缩/摘要（只在会话边界做）。
- 可选改进：把钩子点名集中定义成常量。

## 下一步候选（供用户选）

接一个真实的 after_context_build 知识过滤示例验证缓存不击穿；或开始能力注册/插件加载器；或先用本地 qwen3:4b 跑真实模型验证 JSON 遵从度与降级率。方向由用户定。