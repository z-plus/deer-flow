# Mini DeerFlow Teacher

文档入口：[教学讲义与复习文档分类导航](docs/README.md)。

长期记忆目录已统一为 `users/{identity_key(user_id)}/memory`，复用现有用户目录；旧目录迁移见长期记忆讲义。

第十二阶段第二课已接入 [用户长期记忆](docs/teaching/stage-12-long-term-memory.md)：主图被动采集、
按用户隔离、本地后台防抖提取、新 Thread 冻结注入、摘要前捕获与关闭排空。
memory.enabled 默认关闭，启用需重启；存储/检索/更新已接入当前生产 DeerMem 快照，
事实 Markdown、FTS5、提案门禁与恢复日志均复用生产实现。旧版文件须显式迁移。
来源哈希、中文注释、源码导航及宿主接入范围见讲义。

第十二阶段第一课已接入 [可信身份与资源所有权](docs/teaching/stage-12-trusted-identity.md)：
本地注册/登录、JWT Cookie、账户版本校验、CSRF 和 Thread/Run/SSE 归属检查。
先读 [模块设计](docs/teaching/stage-12-auth-memory-design.md)，再访问 Gateway 根路径体验最小界面。长期记忆见第二课。
密码最少 6 位；auth.allow_default_login 可开启固定 local-user 默认登录，本地已开启。

第十一阶段第一课已接入 [普通 MCP 工具执行闭环](docs/teaching/stage-11-mcp-execution.md)：
配置、工具发现、身份会话复用、Agent 调用、跨循环桥接与资源关闭。
先读 [模块设计](docs/teaching/stage-11-mcp-design.md)，再运行本地 demo_server。
Windows CLI 使用显式 Selector 工厂，stdio MCP 使用专属 Proactor；两种 reload 模式一致。

第十阶段第四课已接入 [Subagent 后端进度事件与恢复](docs/teaching/stage-10-task-events.md)：开始、步骤与终态，支持取消收尾、custom 流及数据库重放。先读 [设计](docs/teaching/stage-10-task-events-design.md)，作业前端已接入卡片与刷新恢复。

第十阶段第三课已接入 [父子 Token 用量归因与预算回填](docs/teaching/stage-10-subagent-usage.md)：真实回调采集、消息归因去重、父预算差额统计与取消终态收据。先读 [设计](docs/teaching/stage-10-subagent-usage-design.md)，不要将事后统计误称为并发硬预算预留。

第十阶段第二课已接入 [AsyncExitStack 资源生命周期](docs/teaching/stage-10-exit-stack.md)：集中登记退出顺序，覆盖部分启动失败、关闭错误和取消排空。子任务执行逻辑保持不变。

第十阶段已接入 [Subagent 普通委派执行闭环](docs/teaching/stage-10-subagents-execution.md)：task、独立子图与循环、结果回传、预算边界以及超时取消清理。先读 [模块设计](docs/teaching/stage-10-subagents-design.md)，再按执行讲义阅读源码。用量回填见第三课，前端进度卡片留待后续。

第九阶段第二课已接入 [技能加载上下文与工具权限](docs/teaching/stage-09-skill-policy.md)：成功加载后保存引用，按 allowed-tools 过滤模型清单并拦截实际工具调用，摘要及 checkpoint 恢复后仍保留策略。

第八阶段已提交。第九阶段先读 [Skills 模块设计与加载链路](docs/teaching/stage-09-skills-design.md)，
从 Skill/Tool 区别、元数据目录和渐进加载开始；Teacher 已接入可信 public 技能的发现、启用校验、目录提示及 read_file 按需读取。配置见 config.example.yaml 的 skills 段，修改后重启。

已同步 [数据库会话目录与事件存储](docs/teaching/stage-08-conversations.md)，对应作业
Vue 调试台迁出浏览器存储的完整服务端链路。

已接入 [统一数据库后端](docs/teaching/stage-08-database-backends.md)：RunStore 与 checkpoint
一起配置 memory/sqlite/postgres；数据库变化需重启。SQLite 已做实际重开验证，
PostgreSQL 需专用测试库联调。数据库展示事件存储已补齐，自动续跑仍未实现。

阶段 8 第一课已提供 [RunStore 参考实现](docs/teaching/stage-08-run-store.md)：接口、内存存储、
RunManager 接入与 Gateway 生命周期。先看 [持久化模块设计](docs/teaching/stage-08-persistence-design.md)，
再看实现。当前仍为内存，SQLite 和事件持久化留待后续课次。

## 与作业代码对齐

阶段 1～6 的中间件、模型工厂、工具、RunManager、SSE 路由与内存流桥接已按
mini-deerflow-backend 对齐。使用 `python -m app.cli --reload` 启动，模型工厂
参数使用 `model=`，模型与中间件配置统一读取 `config.yaml`（密钥由 SDK 管理）。`agent.py` 支持作业工厂入口；
Agent 工厂统一放在 `agents/lead_agent/agent.py`，已删除旧 `graph.py`。
早期 `bridge.py` 导入保留兼容，不维护
独立运行逻辑。正式流实现为 `streaming/memory.py`，错误实现文件名沿用作业的
`llm_error_handling.py`。阶段 7 的 workspace_root 是独立教学增量。

前端调试台仍在 backend/frontend，本次没有复制浏览器依赖和本地配置。

复习与面试：[上下文摘要完整笔记](../mini-deerflow-backend/docs/review/context-summarization-interview.md)，
覆盖基础压缩、生产分块摘要、模型回退和记忆钩子，并区分已实现范围。

这是一个从零学习 DeerFlow 后端核心思想的教学项目，以
`examples/mini-deerflow-backend` 为参照。发行包名为 `mini-deerflow-teacher`，
Python 导入包与目标项目一致，使用 `mini_deerflow`。

## 已完成：阶段 7 第二课（文件与命令工具）

已补齐 [Sandbox 接口与 Provider 策略](docs/teaching/stage-07-sandbox-provider.md)：
工具 → 按身份获取 Sandbox → LocalSandbox 执行；`config.yaml` 的 `sandbox.use`
默认 local，可配置可信 `module:Class` Provider。remote 尚未实现，配置会明确
报错，不会回退本机。实例按用户/thread 复用，Run 释放引用，Gateway 关闭服务。

见 [文件与命令工具](docs/teaching/stage-07-file-tools.md)。Gateway 已注册 write_file、
read_file、str_replace、glob、ls、bash。文件操作映射到当前 thread 目录；
已有文件修改前先读取。host bash 默认关闭，需操作员显式设置
`sandbox.allow_host_bash: true` 后重启；已补路径检查和命令审计。
bash 是宿主机命令，不提供容器隔离，Windows 使用
PowerShell，详见讲义中的命令语义和资源限制。

新课见 [Thread 工作目录生命周期](docs/teaching/stage-07-thread-workspace.md)。Gateway
默认在用户主目录的 .mini-deerflow 下创建用户/thread 隔离目录，可通过
`config.yaml` 的 `sandbox.base_dir` 指定存储根。第二课在此基础上接入文件与命令工具。

配置入口与所有参数见 [统一配置讲义](docs/teaching/configuration.md) 和
[配置示例](config.example.yaml)。首次在 Teacher 目录复制示例为 config.yaml，
中间件修改在下一次 Run 生效；model/sandbox 修改后重启。
配置按文件 mtime_ns 等元数据缓存，未变化时不重复读取 YAML。
旧 MINI_DEERFLOW_* 策略/模型名环境变量不再读取。

本课见 [上下文摘要](docs/teaching/stage-06-summarization.md)。参考实现已接入 Agent：
模型请求前压缩旧历史，摘要成功后保存 summary_text 和近期消息，后续请求
重新注入摘要。配置默认 12000 估算 Token 触发、保留末尾至少 8 条消息；
完整工具配对、系统消息和当前请求可能扩大保留窗口。

第三课讲义见 [Token 预算](docs/teaching/stage-06-token-budget.md)。参考实现按 Run 累计模型报告用量，接近预算时延迟警告，超限时安全终止，并在最终 SSE 发布用量。第二课讲义保留如下。

本课讲义见 [模型错误处理](docs/teaching/stage-06-llm-errors.md)。在第一课的工具错误和循环保护之上，加入短暂性模型错误的有界重试、不可重试错误分类、空响应检测和用户可见降级消息。Token 预算和摘要属于阶段 6 后续课次。

- Python 3.12 `harness/mini_deerflow` 布局
- `harness` 与 `app` 的单向依赖边界
- 不需要 API Key 的确定性假模型
- 十二个学习阶段的机器可读清单
- 最小的 `模型 → 工具 → 模型` Agent 循环
- 未知工具拒绝和最大步数保护
- 使用 LangChain `create_agent()` 创建 Agent 图
- `ThreadState` 继承 `AgentState` 的消息及 reducer 能力
- 使用 `thread_id` 恢复同一会话的状态
- 不同 thread 的消息历史彼此隔离
- FastAPI 创建和查询 Run 的接口
- 后台执行 Agent，HTTP 请求立即返回 `run_id`
- `queued → running → completed/failed` 生命周期
- Gateway lifespan 串联 model → lead agent → RunManager → FastAPI
- 使用 Agent `astream()` 持续产生消息块
- 使用内存 StreamBridge 解耦后台 Run 与 SSE 客户端
- 支持 SSE 历史重放和多个独立订阅者
- 支持取消运行中的 Run，并发布 `cancelled` 终态

教学讲义与阶段考试：

- [`docs/teaching/stage-01-minimal-agent.md`](docs/teaching/stage-01-minimal-agent.md)
- [`docs/teaching/stage-02-agent-state.md`](docs/teaching/stage-02-agent-state.md)
- [`docs/teaching/stage-03-thread-checkpoints.md`](docs/teaching/stage-03-thread-checkpoints.md)
- [`docs/teaching/stage-04-fastapi-async-runs.md`](docs/teaching/stage-04-fastapi-async-runs.md)
- [`docs/teaching/stage-05-sse-cancellation.md`](docs/teaching/stage-05-sse-cancellation.md)
- [`docs/teaching/stage-06-runtime-guards.md`](docs/teaching/stage-06-runtime-guards.md)
- [`docs/teaching/stage-06-llm-errors.md`](docs/teaching/stage-06-llm-errors.md)

## 检查阶段 5 代码

在仓库根目录执行：

```powershell
backend\.venv\Scripts\python.exe -m compileall -q `
  examples\mini-deerflow-teacher\app `
  examples\mini-deerflow-teacher\harness
```

如果尚未创建父工程虚拟环境，请先进入 `backend` 执行 `uv sync`。

## 架构约束

`harness` 是可复用运行层，不得导入应用适配层 `app`；`app` 可以调用
`mini_deerflow`。调用方可以直接使用：

```python
from mini_deerflow.agents import make_lead_agent  # 内部使用 create_agent()
from mini_deerflow.checkpoints import create_memory_checkpointer, thread_config
from mini_deerflow.models import create_chat_model
from mini_deerflow.tools import add
```

测试会自动扫描并保护这条边界。

## 启动第五阶段应用

Gateway 入口位于 `app/gateway/app.py`。FastAPI lifespan 会依次创建模型、
lead agent、checkpointer 和 RunManager，并将它们放入 `app.state`：

```powershell
$env:OPENAI_API_KEY="你的 API Key"
# 首次在 Teacher 根目录复制 config.example.yaml 为 config.yaml；
# 模型 provider/model 名称与中间件参数都在该 YAML 中设置。

backend\.venv\Scripts\uvicorn.exe app.gateway.app:app `
  --app-dir examples\mini-deerflow-teacher
```

创建 Run 后，可以连接 SSE：

```text
GET /api/runs/{run_id}/stream
```

取消 Run：

```text
DELETE /api/runs/{run_id}
```

下一阶段：[第十一阶段 MCP 设计入口](docs/teaching/stage-11-mcp-design.md)。

长期记忆复习与面试整理：[设计、调用流程与重点问答](docs/review/stage-12-memory-review-interview.md)。
