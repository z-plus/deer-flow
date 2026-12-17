# Teacher 统一配置

长期记忆默认关闭，宿主参数 enabled/injection_enabled、SDK超时、关闭预算放 memory；
生产私有参数全部放 memory.backend_config，直接由 DeerMemConfig 校验。包括
storage_path、retrieval_adapter/index_path、debounce/max_wait、queue_max_depth、
watermark_max_keys、max_facts、fact_confidence_threshold、max_injection_tokens、
去重/相关性/审查/整合与容量策略。所有参数是启动快照，修改后重启。
旧平铺 max_pending/max_input_chars/max_fact_chars 等已移除；旧教学数据先停服，
使用 scripts/migrate_teaching_memory.py 验证备份后显式迁移。源码来源与当前闭环见
[长期记忆讲义](stage-12-long-term-memory.md)。记忆不随 database.backend 切换；用户目录复用 identity_key(user_id)，文件位于其 memory 子目录。

auth 为启动快照：allow_registration、token_expiry_days、login_attempts、
login_window_seconds。没有匿名认证回退开关；签名密钥不在 YAML，保存在
sandbox.base_dir/auth/jwt_secret。详见 [身份讲义](stage-12-trusted-identity.md)。
另有 allow_default_login（模板默认 false），启用后可无密码签发固定 local-user
会话；不是自动跳过全部 API 认证。密码长度前后端统一为 6～1024 字符。

MCP：mcp.servers 配置启用的服务器（stdio/http/sse）；init_timeout_seconds
限制发现/会话初始化，call_timeout_seconds 限制实际工具调用，max_sessions
限制身份会话缓存数量。默认不连接任何服务；沿启动快照，修改后重启。
详细配置与边界见 [MCP 执行讲义](stage-11-mcp-execution.md)。

Windows CLI 显式使用 app.gateway.event_loop:create_event_loop 创建 Selector，
不依赖 reload 或全局 policy；stdio MCP 再使用专属 Proactor 线程。

子任务事件配置：subagents.event_poll_interval（默认0.1秒，范围大于0且不超过5）控制父工具观察间隔；subagents.step_max_chars（默认8192，正整数）限制单步骤文本/参数的显示长度。沿启动快照，修改后重启；不影响模型上下文或Token预算，见 [事件讲义](stage-10-task-events.md)。

数据库扩展：新增 database 节，同时控制 RunStore 与 checkpoint，变化需重启。
配置示例和生命周期见 [数据库后端讲义](stage-08-database-backends.md)。

## 从哪里看

1. `config.example.yaml`：所有已开放参数与中文用途说明。
2. `harness/mini_deerflow/config.py`：YAML 读取、类型/范围/阈值校验。
3. `app/gateway/app.py`：lifespan 保存 app.state.config 启动快照，初始化共享服务。
4. `harness/mini_deerflow/agents/lead_agent/agent.py` → `middleware/guards.py`：
   按已校验配置构造中间件。每个中间件内部仍保留自己的校验，保护直接 Python 调用。
5. `harness/mini_deerflow/sandbox/config.py`：将 YAML 设置转为 Provider 不可变配置。
6. `app/gateway/agent_runtime.py`：每 Run 取配置，有中间件变化才重新构造图。

生产对照：`backend/packages/harness/deerflow/config/app_config.py`、
`config/loop_detection_config.py`、`config/token_budget_config.py`、
`config/summarization_config.py`、`config/sandbox_config.py`。
沿用“集中配置 → 校验模型 → 注入组件”的分层；仅列 Teacher 已实现的参数，
没有复制生产的完整配置、模型回退、记忆或授权能力。

## 启动与修改

在 Teacher 根目录首次执行：

```powershell
Copy-Item config.example.yaml config.yaml
python -m app.cli --reload
```

已有 config.yaml 时先按示例手动迁移，不直接覆盖已有设置。
config.yaml 已被仓库忽略，不应提交本地部署配置。示例保留在 Git。
配置固定相对 Teacher 项目根目录查找，与启动 cwd 无关。
中间件参数修改后下一次 Run 生效；model/sandbox 仍需重启。
显式脚本可调用 `load_config(path)`，再把结果传给 `make_lead_agent(config=...)`。
相对 sandbox.base_dir 以配置文件所在目录为基准；`~` 展开到当前服务用户主目录。

| 配置节 | 作用 |
| --- | --- |
| model | 模型 provider 与 model 名称 |
| llm_error_handling | 最大尝试次数（含首次）、退避基础秒数 |
| loop_detection | 警告次数、停止次数、检测窗口 |
| token_budget | 每次 Run 的累计 Token 预算、警告与停止比例 |
| summarization | 历史上下文估算 Token 触发值、近期消息保留数 |
| sandbox | Provider、存储根、空闲缓存上限、host bash 开关 |

工具错误处理和审计没有新增可调参数，规则仍与对应课程/生产规则一致。
token_counter 等 Python 函数依赖不能直接写到 YAML，只能通过代码注入。
Python 工厂现有的显式阈值参数仍可用于测试和嵌入调用，Gateway 只使用 YAML。
MINI_DEERFLOW_HOME、MINI_DEERFLOW_SANDBOX_USE、模型名称等旧环境变量不再读取。
SDK 访问模型所需的 API Key 仍使用其凭据机制；不要把密钥提交到配置示例。
命令执行器读取 PATH/SystemRoot 等操作系统运行环境属于进程执行依赖，
与从环境变量读取中间件策略是两回事。

文件不存在、顶层不是对象、未知字段、类型错误及阈值顺序错误都在启动时失败。
例如字符串 `"false"` 不能代替布尔 `false`；
loop_detection 要求 `1 <= warn_threshold < hard_limit <= window_size`；
预算要求 `0 < warn_threshold < hard_stop_threshold <= 1`。
不会因为配置错误静默采用默认值，也不允许旧环境变量暗中打开 host bash。

## mtime 缓存与动态加载

`load_config()` 每次先 stat 文件，使用 `(mtime_ns, size, inode)` 元数据签名，
并按规范化绝对路径区分缓存。签名相同则返回已解析配置的深拷贝，
不重新打开文件或解析 YAML；签名不同才读取、校验并提交缓存。
使用“不相等”判断而非“比旧时间大”，因此 mtime 倒退也会触发重新读取。

重载时比较同一打开文件读取前后的 fstat，以及读取后路径的 stat。
保存过程中被改写或原子替换时最多重试三次，避免把旧内容缓存为新签名。
锁保护比较、重读与提交；返回深拷贝防止调用者修改缓存中的嵌套对象。
文件损坏、缺失或校验失败仍明确报错，不静默用旧策略执行新 Run。
修复文件后下一次调用可以恢复，无需清空缓存。

**缓存命中与参数生效不是同一件事。** 中间件构造时已保存参数，
只让 load_config 返回新值并不会修改已创建的中间件。
因此 Gateway 使用 ReloadingAgentRuntime，在每个 Run 开始前重新取快照：

1. 通过 asyncio.to_thread 读取/选择配置，避免同步文件 I/O 阻塞事件循环。
2. 中间件参数没变则复用现有图；变化则调用 make_lead_agent/create_agent 构造新图。
3. 新旧图共享 checkpointer、工具与模型客户端，不清空会话历史。
4. 每次调用保存选中的图引用；已开始的流继续使用旧图，不在中途改变预算或阈值。
5. model/sandbox 配置变化只记录重启提示，当前仍使用 lifespan 的启动快照。
   app.state.config 代表启动配置，不是每次 Run 的最新中间件配置。

选图线程通过 Task + shield 等待；取消 Run 时先排空准备工作，再传播取消。
取消 await 不能强杀线程，不能让构造图的后台线程与 Provider 关闭发生竞争。

此处 model 客户端也保留启动快照，是 Teacher 当前的生命周期范围。
Sandbox 的重启边界对照生产 `config/reload_boundary.py`，不能通过重载 YAML
直接替换仍有执行引用的 Provider、工作目录或 host bash 开关。

本实现按需求使用元数据缓存。生产 `config/file_signature.py` 另外校验内容摘要，
可以发现“内容变化但 mtime、大小及文件标识全部保持不变”的情况；
Teacher 这版无法发现该类修改，需让文件时间实际改变或重启。
这是明确的范围差异，不能宣称与生产的内容签名检查完全等同。

## 验证边界

Teacher 的配置/策略测试使用假模型与假执行器，另用无害 echo 验证本机 Shell。
危险命令只验证分类或确认执行器未被调用，不会真实执行。
这不等于真实模型服务联调，也不意味着 LocalSandbox 已提供 OS 隔离。
