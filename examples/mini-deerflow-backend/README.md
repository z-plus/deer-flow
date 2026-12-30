# Mini DeerFlow Backend

文档入口：[教学讲义与复习文档分类导航](docs/README.md)。

长期记忆目录已统一为 `users/{identity_key(user_id)}/memory`，复用现有用户目录；旧目录迁移见长期记忆讲义。

这是一个从零复刻 DeerFlow 后端核心思想的教学项目。它不是生产版 DeerFlow，也不会导入现成的 `deerflow.*` 实现；我们会从一个最小 Agent 开始，每一阶段只加入一个新的架构边界。

## 当前状态

长期记忆已从 Teacher 同步，见 [设计与调用流程](docs/teaching/stage-12-long-term-memory.md)。
现已接入当前生产 DeerMem 的事实 Markdown、FTS5、结构化提案门禁和事务恢复核心。
私有配置移到 backend_config，旧单文件教学数据须先停服并显式迁移。
主图被动采集、按用户隔离、后台防抖提取、新 Thread 冻结注入、摘要前捕获与关闭排空。
memory.enabled 默认 false，启用后重启；现有主工具审批继续生效，子图不采集临时任务。

主 Agent 已接入 [工具审批](docs/review/main-tool-approval.md)：请求批准/帮我批准，
写工具参数卡片、批准/拒绝、刷新恢复与等待时停止。子 Agent 本轮不审批。
每次人工审批默认等待 300 秒。可在 `config.yaml` 设置 `tool_approval.timeout_seconds`，后续 Run 使用新值。超时自动拒绝，迟到的批准返回 HTTP 409。
这是活跃进程等待，不支持服务重启后续跑审批；历史请求会失效。

第十二阶段第一课已同步：[可信身份与资源所有权](docs/teaching/stage-12-trusted-identity.md)。
需登录后访问私有对话，前端已接入账号会话和 CSRF；不再传入客户端 user_id。
首次注册只拥有新账号数据，旧 local-user 对话保留原归属，不会自动转移。
密码最少 6 位；可配置 auth.allow_default_login 开启固定 local-user 默认登录，
直接访问其旧数据，不做归属迁移。本地已开启，修改后重启生效。

第十一阶段 MCP 已同步：[普通工具接入讲义](docs/teaching/stage-11-mcp-execution.md)。
包含工具发现、按用户与会话复用连接、同步/异步调用、取消排空和 Windows 兼容。
默认不启用外部服务，按 config.example.yaml 的 mcp 示例配置后重启。
本课复习：[MCP 工具、会话与异步生命周期](docs/review/stage-11-mcp-review.md)。
Windows CLI 已显式固定 Selector，stdio MCP 使用独立 Proactor，兼容 psycopg。

任务事件已同步：[Subagent 后端进度与恢复讲义](docs/teaching/stage-10-task-events.md)。含开始、步骤、终态、取消清理和 SQLite 重放；前端已接入子任务卡片，支持状态、步骤、结果、用量及刷新恢复。

父子用量复习：[第十阶段第三课：Token 归因与差额预算](docs/review/stage-10-subagent-usage-review.md)。包含多子任务合并、消息去重及取消收尾补计。

生命周期复习：[第十阶段第二课：AsyncExitStack 与取消排空](docs/review/stage-10-exit-stack-review.md)。资源初始化已拆分为独立方法，lifespan 负责顺序编排。

Subagent 复习：[第十阶段：设计、执行链路与资源生命周期](docs/review/stage-10-subagents-review.md)。覆盖四个模块、异步 API、轮次限制、取消排空及 AsyncExitStack 后续改造思路。

Skills 学习复习：[第九阶段：模块设计、加载流程与工具策略](docs/review/stage-09-skills-review.md)。覆盖两个中间件、skill_context、摘要协作及关键代码示例。

本阶段完整复习：[第八阶段：持久化设计、事务与状态一致性](docs/review/stage-08-review-interview.md)。

对话列表、标题、用户消息和回答事件现由数据库保存，前端不再新增浏览器
持久化副本。刷新从 API 恢复；旧记录会确认迁移成功后清理，详见
[数据库对话与事件](docs/teaching/stage-08-conversations.md)。使用 sqlite/postgres 后端。

Run 元数据与 checkpoint 已支持统一的 memory/sqlite/postgres 配置，见
[数据库后端讲义](docs/teaching/stage-08-database-backends.md)。配置模板默认 SQLite，
修改 database 后重启；数据库模式下事件也会落库，重启不自动恢复执行任务。

上一阶段复习：[工作目录、Sandbox、工具与动态配置](docs/review/stage-07-review-interview.md)。

阶段 01～05 复习文档按“模块设计 → 调用流程 → 实现重点 → 面试追问”组织：

- [01：最小工具调用 Agent](docs/review/stage-01-review-interview.md)
- [02：create_agent 与状态设计](docs/review/stage-02-review-interview.md)
- [03：Thread 与 Checkpoint](docs/review/stage-03-review-interview.md)
- [04：Gateway 与异步 Run](docs/review/stage-04-review-interview.md)
- [05：SSE、事件桥与取消](docs/review/stage-05-review-interview.md)

已同步 [统一配置、缓存与按 Run 动态加载](docs/teaching/configuration.md)：
`config.yaml` 集中配置中间件与模型名称，配置未变时复用解析缓存，
中间件变更在下一次 Run 生效。model/sandbox 变更需重启。
自定义模型与 API_KEY/BASE_URL 凭据接入、原有工具列表保持原有方式。
模板见 [config.example.yaml](config.example.yaml)，本地 config.yaml 不提交。

启动 Web 服务（在本项目目录执行，模型凭据通过环境变量配置）：

```bash
uv sync --extra dev
uv run mini-deerflow --reload
```

默认监听 `127.0.0.1:8001`，接口文档位于 `/docs`。
可通过 `--host` 和 `--port` 修改监听地址和端口。

项目包含以下基础能力：

- 独立 Python 3.12 包
- `harness` 与 `app` 的单向依赖边界
- 不需要 API Key 的确定性假模型 fixture
- 示例配置和离线测试入口

目前已接入 Agent、中间件、HTTP/SSE、内存 checkpoint 与本地 Sandbox；
远程隔离环境及完整生产能力仍属于后续范围。

## 范围

最终示例仅面向单机、单进程学习环境，使用本地 SQLite 和本地 workspace。它不会实现 PostgreSQL/Redis 多实例、Kubernetes、调度任务、IM 渠道、OIDC/PAT 或生产扩展系统。

## 环境与初始命令

本项目是父工程 `backend` uv workspace 的成员，共用 `backend/.venv` 和
`backend/uv.lock`，不要在本目录创建独立虚拟环境或锁文件。要求 Python 3.12+。

首次初始化时，从仓库的 `backend/` 目录运行：

```bash
uv sync
uv run python -c "import mini_deerflow; print(mini_deerflow.__version__)"
uv run pytest ../examples/mini-deerflow-backend/tests -q
```

`uv sync` 会在父工程的 `backend/.venv` 中以可编辑方式安装当前包及模型依赖；
IDE 请选择 `backend/.venv` 作为 Python 解释器。由于是可编辑安装，修改
`harness/mini_deerflow/` 后不需要重新安装即可在代码中导入最新实现。

测试默认离线运行，不读取模型凭据。配置起点见 [`config.example.yaml`](config.example.yaml)。

## 十二个学习阶段

### 调用流式接口

Gateway 启动后，在本项目目录运行：

```bash
uv run python scripts/request_stream.py "请计算 12 + 30"
```

脚本向 `http://127.0.0.1:8001/api/threads/demo-thread/stream` 发送 POST，
逐行打印 SSE。可通过 `--base-url`、`--thread-id`、`--user-id` 指定服务和会话。
Ctrl+C 断开客户端连接；这不会主动取消服务端 Run。

订阅已有 Run（POST `/api/runs/{run_id}/stream`，不传请求体）：

```bash
uv run python scripts/request_stream.py --run-id YOUR_RUN_ID
uv run python scripts/request_stream.py --run-id YOUR_RUN_ID --last-event-id 7
```

也可以使用专门的已有 Run 订阅脚本：

```bash
uv run python scripts/request_run_stream.py YOUR_RUN_ID
uv run python scripts/request_run_stream.py YOUR_RUN_ID --last-event-id 7
```

`--last-event-id` 通过 `Last-Event-ID` 请求头传给服务端，用于断线续传。

| 阶段 | 交付结果 | 主要生产代码映射 |
| --- | --- | --- |
| 1 | 最小工具调用 Agent | [`lead_agent/agent.py`](../../backend/packages/harness/deerflow/agents/lead_agent/agent.py) |
| 2 | 显式 StateGraph 与 reducer | [`thread_state.py`](../../backend/packages/harness/deerflow/agents/thread_state.py) |
| 3 | thread 与 checkpoint | [`runtime/checkpointer/`](../../backend/packages/harness/deerflow/runtime/checkpointer/) |
| 4 | FastAPI 与异步 Run | [`runtime/runs/manager.py`](../../backend/packages/harness/deerflow/runtime/runs/manager.py) |
| 5 | SSE、取消、StreamBridge | [`runtime/stream_bridge/`](../../backend/packages/harness/deerflow/runtime/stream_bridge/) |
| 6 | 错误、循环、Token、摘要中间件 | [`agents/middlewares/`](../../backend/packages/harness/deerflow/agents/middlewares/) |
| 7 | thread workspace 与文件工具 | [`sandbox/`](../../backend/packages/harness/deerflow/sandbox/) |
| 8 | SQLite Run/Event 与事件重放 | [`runtime/events/`](../../backend/packages/harness/deerflow/runtime/events/) |
| 9 | Skills | [`skills/`](../../backend/packages/harness/deerflow/skills/) |
| 10 | MCP 工具 | [`mcp/`](../../backend/packages/harness/deerflow/mcp/) |
| 11 | 同步 Subagent | [`subagents/`](../../backend/packages/harness/deerflow/subagents/) |
| 12 | 本地认证与显式长期记忆 | [`agents/memory/`](../../backend/packages/harness/deerflow/agents/memory/) |

## 目录边界

```text
harness/                   # Python 包源码根目录
`-- mini_deerflow/         # 可复用能力；导入名为 mini_deerflow
    |-- learning_stages.py # 十二阶段与目标包的机器可读清单
    |-- agents/            # 1-2: Agent 与显式状态图
    |-- models/            # 1: 模型构造
    |-- tools/             # 1, 7: 内置工具
    |-- checkpoints/       # 3: thread checkpoint
    |-- runtime/           # 4-5: Run 生命周期与取消
    |-- streaming/         # 5: 事件流与 SSE 桥接
    |-- middleware/        # 6: 运行中间件
    |-- sandbox/           # 7: thread workspace
    |-- persistence/       # 8: SQLite Run/Event
    |-- skills/            # 9: Skills
    |-- mcp/               # 10: MCP
    |-- subagents/         # 11: Subagent
    `-- memory/            # 12: 长期记忆
app/                       # 应用适配层；可以导入 mini_deerflow
    |-- gateway/           # 4: FastAPI 组装与生命周期
    |-- routers/           # 4-5, 7: HTTP/SSE/上传接口
    `-- auth/              # 12: 本地认证
```

调用方使用 `from mini_deerflow.models import create_chat_model`，不需要在导入路径中出现 `harness`。这些包现在只声明职责，不包含未来阶段的业务实现。边界测试会扫描 `mini_deerflow` 的 Python import，阻止它反向依赖 `app`。这与 DeerFlow 的 Harness/App 分层一致。

## 阶段 0 验收

从仓库的 `backend/` 目录运行：

```bash
uv run pytest ../examples/mini-deerflow-backend/tests -q
```

验收问题：

1. 为什么 `harness` 不应该导入 `app`？
2. 为什么基础测试不调用真实模型？
3. 为什么这里维护一份逐步演进的代码，而不是复制十二套阶段目录？

答案应分别涉及可复用运行层、测试确定性，以及避免多份实现漂移。
# 复习笔记

- [DeerFlow 上下文摘要与面试复习](docs/review/context-summarization-interview.md)

# 子任务进度界面

前端已接入子任务卡片，展示执行状态、模型与工具步骤、最终结果及累计 Token，
并支持数据库事件刷新恢复和重放去重。实现与阅读顺序见
[第十阶段进度事件讲义](docs/teaching/stage-10-task-events.md)。


本课复习：[Subagent 进度事件设计与面试](docs/review/stage-10-task-events-review.md)。

长期记忆复习与面试整理：[设计、调用流程与重点问答](docs/review/stage-12-memory-review-interview.md)。
