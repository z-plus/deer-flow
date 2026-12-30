# 统一配置、缓存与按 Run 动态加载

长期记忆默认关闭，宿主参数 enabled/injection_enabled、SDK超时、关闭预算放 memory；
生产私有参数全部放 memory.backend_config，直接由 DeerMemConfig 校验。包括
storage_path、retrieval_adapter/index_path、debounce/max_wait、queue_max_depth、
watermark_max_keys、max_facts、fact_confidence_threshold、max_injection_tokens、
去重/相关性/审查/整合与容量策略。所有参数是启动快照，修改后重启。
旧平铺 max_pending/max_input_chars/max_fact_chars 等已移除；旧教学数据先停服，
使用 scripts/migrate_teaching_memory.py 验证备份后显式迁移。源码来源与当前闭环见
[长期记忆讲义](stage-12-long-term-memory.md)。记忆不随 database.backend 切换；用户目录复用 identity_key(user_id)，文件位于其 memory 子目录。

主工具审批：`tool_approval.timeout_seconds` 默认 300 秒，必须是有限正数。每次 Run 读取配置快照，独立为每条人工审批计时。超时按拒绝处理。
`tool_approval.read_only_tools` 配置只读例外，未知注册工具/MCP 默认
需要审批。每次 Run 的 approval_mode=request/auto 由创建请求固定；子 Agent
不接入本轮审批。流程与生命周期见 [工具审批讲义](../review/main-tool-approval.md)。

auth 为启动快照：allow_registration、token_expiry_days、login_attempts、
login_window_seconds。没有匿名认证回退开关；签名密钥不在 YAML，保存在
sandbox.base_dir/auth/jwt_secret。详见 [身份讲义](stage-12-trusted-identity.md)。
另有 allow_default_login（模板默认 false），启用后可无密码签发固定 local-user
会话；不是自动跳过全部 API 认证。密码长度前后端统一为 6～1024 字符。

MCP 配置位于 mcp：servers 声明 stdio/http/sse 服务，默认空；
init_timeout_seconds 限制发现/初始化，call_timeout_seconds 限制工具调用，
max_sessions 限制身份会话缓存数量。修改后重启；详见
[MCP 执行讲义](stage-11-mcp-execution.md)。

Windows CLI 显式使用 app.gateway.event_loop:create_event_loop 创建 Selector，
不依赖 reload 或全局 policy；stdio MCP 再使用专属 Proactor 线程。

子任务事件：`subagents.event_poll_interval` 默认0.1秒（大于0且不超过5），控制父工具观察间隔；`subagents.step_max_chars` 默认8192（正整数），限制单步骤文本/参数显示长度。二者沿启动快照，修改后重启；不影响真实模型上下文与Token统计，见 [事件讲义](stage-10-task-events.md)。

数据库扩展：新增 database 节，同时控制 RunStore 与 checkpoint，变化需重启。
配置示例与生命周期见 [数据库后端讲义](stage-08-database-backends.md)。

## 阅读顺序

1. `config.example.yaml`：支持的模型、中间件与 Sandbox 配置。
2. `harness/mini_deerflow/config.py`：配置模型、`_cache`、`_signature()`、`load_config()`。
3. `harness/mini_deerflow/runtime/agent_runtime.py`：`astream/ainvoke` → `_agent_for_run` → `_select_agent`。
4. `app/gateway/app.py`：lifespan 保存启动快照、初始化共享服务与运行适配器。
5. `harness/mini_deerflow/agents/lead_agent/agent.py` → `middleware/guards.py`：
   将校验后的配置注入实际中间件构造函数。

对应当前 DeerFlow 的 `backend/packages/harness/deerflow/config/app_config.py`、
`file_signature.py`、`reload_boundary.py`。沿用集中校验、配置快照与基础设施重启
边界；本版按需求使用元数据缓存，未复制生产的内容摘要校验和全部配置项。

## 配置入口

实际读取本项目根目录的 `config.yaml`，该文件被 Git 忽略。
首次可复制 `config.example.yaml`；已有配置时按模板迁移，不直接覆盖。
默认文件位置由 config.py 自身路径确定，不依赖启动工作目录。
相对 `sandbox.base_dir` 以配置文件所在目录为基准，`~` 展开为当前用户主目录。

模型 provider/model 默认保留当前 `custom` 与 `deepseek-v4.1-flash`。
API_KEY、BASE_URL 仍沿用现有 .env 凭据接入，不提交到 YAML 模板。
MINI_DEERFLOW_HOME、MINI_DEERFLOW_SANDBOX_USE 等旧策略环境变量不再读取。
host bash 默认关闭；可信任务可显式设置 sandbox.allow_host_bash: true，重启后生效。
已接入命令审计与路径检查，但 LocalSandbox 不提供宿主机权限隔离。

## 两层缓存与实际调用流程

```text
HTTP 路由 → RunManager.create_run → 后台 _execute
  → ReloadingAgentRuntime.astream
  → _agent_for_run：线程中选择图
  → _select_agent → load_config
      文件签名相同：使用缓存配置的深拷贝
      文件签名不同：读 YAML → 校验 → 更新缓存
  → 中间件有效参数相同：复用已有图
    中间件有效参数不同：make_lead_agent → create_agent 构造新图
  → 本次选中图的 astream → 模型/工具 → RunManager 发布事件
```

load_config 每次 stat 文件，比较 `(mtime_ns, size, inode)`，未变时不打开文件、
不重新解析 YAML。使用“不相等”而不是“大于”，mtime 倒退也能触发重载。
读文件前后检查打开文件与文件路径签名，遇到并发保存/替换最多重试三次。
锁串行化比较、读取、提交；返回深拷贝，避免调用者改坏其他 Run 的配置。
非法、缺失或持续变化的文件明确报错，不把错误配置写入缓存，也不静默采用旧策略。

文件重新解析不等于中间件参数已经更新，因为实例在构造时保存了参数。
因此运行适配器在每个 Run 开始前取新配置，必要时重新调用 Agent 工厂。
只改 YAML 注释会重新解析，但有效参数没变，不会重建图。

例如预算从 100000 改成 50000：已开始的 Run 保留旧图与旧预算，
下一个 Run 使用新图与新预算，再下一个无变化的 Run 复用新图。
新旧图共享模型、工具和 checkpointer，既有会话消息不会因重建图被清空。
独立 Python 代码若直接持有 make_lead_agent 返回的图，其参数仍固定；
Gateway 的动态行为由 ReloadingAgentRuntime 提供。

## asyncio 与取消

stat、读 YAML、构造图是同步操作，通过 asyncio.to_thread 放到线程中执行，
避免阻塞事件循环。Task 保存准备工作的强引用；shield 防止外层取消直接
取消子任务等待。外层 Run 取消时，先排空准备任务，再重新抛出 CancelledError。
因为取消 await 不会强杀线程，不能在 Provider 已关闭后还遗留后台构造工作。

## 生效边界与限制

| 配置 | 生效时间 |
| --- | --- |
| 模型重试、循环检测、Token 预算、摘要参数 | 下一次 Run 开始时 |
| model 与 sandbox 全部字段 | 重启后；运行时改动只记录提示，继续使用启动快照 |

app.state.config 是启动快照，不代表每个 Run 的最新中间件设置。
不会在线替换已有 Provider、目录根或模型客户端。
配置没有后台监听线程，而是在下一次调用时检查更新。
若内容变化但 mtime、文件大小及文件标识全部保持不变，元数据缓存无法发现；
需要改变文件时间或重启。生产额外校验内容摘要，覆盖这类情况。

本次验证包括缓存与取消检查、假模型真实 Agent 图执行、参数更新和会话历史
保留；没有调用真实模型服务。
