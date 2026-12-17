# Teacher 教学实现

阶段12第二课已升级：local.py 适配当前生产 DeerMem 的存储/检索/更新快照。
scripts/sync_deermem.py 记录来源哈希，中文注释不改算法，测试对比 AST 与资源。
用户授权路径适配：统一 users/{identity_key(user_id)}/memory，与 threads 共用父目录；
全量索引扫描和作用域哈希检查同时适配，除此之外不改生产算法。快照校验归一化此差异。
旧原始ID目录通过 migrate_memory_layout.py 停服显式迁移，校验目标/ZIP备份后归档。
JSON 只存共享摘要，事实独立 MD；复用生产用户锁/修订/恢复日志和 FTS5 回退。
结构化更新遵守生产门禁、纠正、强化、审查、整合与容量策略，水位有界 LRU。
MemoryMiddleware 仅由主图显式注入共享服务，子图默认不捕获临时委派提示。
主图 memory_policy 即使关闭服务也保留清理入口，移除旧 checkpoint 的冻结记忆。
首次 before_agent 冻结用户级 HumanMessage 与 memory_owner，after_agent 入队；
摘要成功提交前 MemoryFlushHook 捕获原素材，保留记忆提示。不得提升为系统角色。
Gateway _init_memory 登记关闭，Manager 排空后记忆再排空。memory 配置为启动快照，
重建图复用同一后端；memory.backend_config 校验生产参数，旧平铺规则移除。
旧教学文件须停服后显式备份迁移，不静默覆盖真实数据。
不宣称内存队列抗崩溃、完整 Gateway 多 worker、PII 或主动工具已接入。
详见 docs/teaching/stage-12-long-term-memory.md；作业已按用户要求同步，并保留其主工具审批。

用户指定扩展：密码最少6位；auth.allow_default_login 控制固定 local-user 默认
登录，JWT 带 mode=default，关闭后旧默认令牌拒绝。不创建/迁移用户，不让请求
选择任意身份；继续校验 Cookie/CSRF/owner。模板默认关闭，本地配置可明确开启。

阶段12第一课：app/auth 管密码/JWT/Cookie认证，routers/auth.py 提供公开注册与
登录、受保护 me/logout/change-password。UserStore 与 Run/Thread 共用存储配置，
_init_auth 在存储后初始化；不从 body/query/header 自报身份，不提供匿名回退。
Thread/Run/SSE/取消都取 request.state.user 并检查 owner；后台只传可信 UUID。
auth 为启动快照；JWT 密钥只在工作根 auth/jwt_secret，不读取或提交真实密钥。
旧 local-user 数据不自动接管；导入旧记录去重后剔除服务器引用。memory 模式
也登记线程归属，防止同 checkpoint 混用。详见 docs/teaching/stage-12-trusted-identity.md。

Windows CLI 通过 app.gateway.event_loop:create_event_loop 显式选择 Selector，
兼容新版 Uvicorn 的 loop_factory；不能仅设置全局 policy 依赖 reload 行为。

阶段 11 第一课：mcp/config.py 校验，client.py 转换连接参数，runtime.py
发现工具并按 user/thread/server 缓存会话。SDK 会话由专门 owner Task 创建、
退出；Gateway 退出栈只登记 MCPRuntime.aclose，不能跨 Task 退出 SDK 上下文。
MCP 早于 SubagentRuntime/Manager 登记，执行排空后才关闭会话；子图调用桥接
回 Gateway 循环。mcp 配置为启动快照。普通工具边界与后续能力见
docs/teaching/stage-11-mcp-execution.md；stdio 是宿主机进程，不是 LocalSandbox 隔离。
Windows Gateway 若使用 Selector，MCP 自动使用专属 Proactor 线程；协议资源
始终只属于同一个循环，关闭时先排空、再停循环并 join，不修改 Gateway policy。

阶段 10 第四课：step_events.py 纯转换，Executor 从 values 采集全部新步骤，
父 task 观察加锁快照。事件为 custom/data.type=task_*；Gateway 使用 Run 级
发布入口，独立图用 custom writer，两条通道不重复发送。取消先排空再发终态。
只显示截断步骤，不改模型上下文与消费；usage 是累计快照，不再计入父账本。
数据库使用已有事件历史和游标重放。协议及生产差异见 docs/teaching/stage-10-task-events.md。

阶段 10 第三课：子用量由每次执行的 SubagentTokenCollector 回调采集，
清理后回传终态快照。task 元数据使用 subagent_token_usage 和执行 UUID。
CompletedSubagentUsageMiddleware 在 after_model 先于父预算回填，
保持消息 ID、配对调用、多结果合并与已归因标记；不扫描跨 Run 全局缓存。
父预算仍按 seen 差额累计。取消不伪造工具消息，Run 收尾补计尚未计入的
终态收据，不能将收据与已回填消息重复相加。见 docs/teaching/stage-10-subagent-usage.md。

阶段 10 第二课：Gateway lifespan 使用 AsyncExitStack 组织依赖；登记顺序
为存储、事件桥、Provider、子运行时、Manager，退出顺序相反。
各资源初始化和登记封装为 app.py 的 _init_* 方法，lifespan 只编排调用；
所有方法接收同一退出栈，不能在局部方法返回时提前关闭服务资源。
异步关闭回调经 _close_resource 在退出时创建协程并 drain_close 排空。
SubagentRuntime 先登记幂等 stop 再 await start，覆盖部分启动失败。
不要把 stack 当取消保护；各组件 finally 与内部排空语义仍然保留。
对应讲义 docs/teaching/stage-10-exit-stack.md，作业代码不自动同步。

阶段 10：subagents/ 提供普通 task 闭环。Gateway lifespan 显式 start/stop
隔离循环服务，Run 排空后停止子执行，再关闭 Provider 与存储。
子图使用 create_agent、checkpointer=False，不传父租约/预算/全部消息。
服务端执行 UUID 与外部 tool_call_id 分开；完成通知必须晚于资源清理。
父取消不得仅取消跨线程 Future，要发送实际取消并排空；禁止递归 task。
subagents 及子工具配置为启动快照。子用量经第三课回填父预算；非并发硬预扣。
本课范围与生产差异见 docs/teaching/stage-10-subagents-execution.md。

阶段 9 第二课：skills/middleware.py 在成功读取后标记证据，before_model
核对调用与结果后覆盖合并 skill_context；必须先于摘要提取引用。
tool_policy.py 按生产规则对显式 allowed-tools 取并集；read_file 始终保留。
模型请求过滤与实际工具调用拦截必须同步/异步对称；不得仅依赖提示词。
引用持久化到 ThreadState，权限从可信目录查，不信任模型自报或正文声明。
后续范围和同批并行调用边界见 docs/teaching/stage-09-skill-policy.md。

阶段 9 第一课：skills/catalog.py 提供可信 public 技能元数据与只读读取服务。
Gateway 启动创建并共享目录；skills 配置需重启，重建图复用目录。
SkillsMiddleware 仅注入 runtime.context，模型通过现有 read_file 按需读取。
不得把 enabled 当完整工具授权；本课拒绝尚未实现的授权字段。
本机读取与生产 Sandbox 投影的差异见 docs/teaching/stage-09-skills-design.md。

数据库对话接口、会话轮次登记和 DatabaseStreamBridge 与作业同步，见
docs/teaching/stage-08-conversations.md。展示历史与 checkpoint 分开，不能让摘要
删除已保存的对话事件；数据库事件不走内存延迟淘汰。旧记录迁移需幂等。

RunStore 与 checkpoint 后端统一由 database 配置选择。persistence/provider.py
管理连接与引擎生命周期，Gateway 排空 Manager 后才能退出存储上下文。
database 与 model/sandbox 一样是启动快照，不能被配置热更新在线替换。
SQLite 共用 deerflow.db；PostgreSQL 使用 asyncpg ORM + psycopg checkpoint 池。
只创建当前教学表，尚未移植生产 Alembic、自定义 schema 和多 worker 恢复。
实际能力与验证范围见 docs/teaching/stage-08-database-backends.md。

阶段 8 第一课：Run 数据契约位于 runtime/run_schemas.py，存储接口与内存实现
位于 runtime/run_store/。RunManager 通过 Store 读写元数据，自己只管理 Task
与执行流程；不得再维护第二份 Run 记录字典。Gateway 创建并注入 Store，
排空 Manager 后才关闭它；外部注入的 Store 不由 Manager 越权关闭。
本课未提供 SQLite、事件持久化、幂等创建或跨进程恢复；验收边界见
docs/teaching/stage-08-run-store.md。原 runtime/runs.py 与公共类型导入保持兼容。

运行策略统一由 Teacher 根目录 config.yaml 提供；config.example.yaml 是可提交
模板。harness/mini_deerflow/config.py 按路径及 mtime_ns/size/inode 缓存校验结果。
Gateway lifespan 保存启动快照；app/gateway/agent_runtime.py 每 Run 重新取配置，
中间件变化时重新构造 create_agent 图，旧 Run 保留原图和配置快照。
不得再用 MINI_DEERFLOW_* 环境变量读取中间件、
Provider 或模型名称策略。SDK 密钥和操作系统 PATH 不属于策略参数。
model/sandbox 属于启动配置，变化后记录重启提示并继续使用启动快照；
不得在线切换现有 Provider。新增可调参数同步补配置模型、模板和 configuration.md。
LocalSandbox 默认禁止 host bash，开关在实际执行边界检查；命令先静态审计，
再校验原始路径、映射虚拟路径后执行。不得将这些检查当成 OS 隔离。
审计规则参照生产 sandbox_audit_middleware.py；同步/异步行为须一致。

asyncio 教学注释需逐处解释为什么 await、阻塞操作为何 to_thread、Task 的
创建与等待、shield 的取消边界和清理后的异常传播；不能只写“异步执行”。
关键取消流程应配具体执行顺序，避免把取消线程等待解释成强杀线程或回滚。

阶段 7 第二课：工具层只依赖 Sandbox 接口，读 hash 和写前版本在
tools/filesystem.py；LocalSandbox 使用 sandbox/files.py 和 commands.py 执行。
SandboxProvider 按配置选择且按用户/thread 校验归属，实例对象不进入 State。
SandboxMiddleware 立即获取，after_agent 与 RunManager.finally 幂等释放；
Gateway 排空后关闭 Provider。远程、惰性预热和完整租约留待后续，不能假实现。
Gateway 显式注册工具；不得把 cwd 或路径校验宣称为宿主机命令的安全沙箱。
限制、取消语义及生产差异见 docs/teaching/stage-07-file-tools.md，新增工具需保留
ToolRuntime 的隐藏注入契约及同步/异步对应实现。

agent.py 只保留 RequestContext、_build_middleware 和 make_lead_agent。
历史手写循环及 build_agent_graph 别名已移除，调用方统一使用 make_lead_agent。

后续教学以 mini-deerflow-backend 当前阶段接口为基线：模型工厂 model=，
SSE POST 路由、RunManager messages+values 流、streaming/memory.py 与
middleware/llm_error_handling.py。旧图工厂和流模块名仅用于兼容导入，不新增分叉实现。
同步代码不得复制 .env、虚拟环境、缓存或硬编码服务商密钥。

阶段 7 第一课：sandbox/workspace.py 管理用户/thread 三类目录，由 Gateway
配置根目录后注入 agent.py → guards；thread_data 每次 before_agent 重算。
目录生命周期和模型文件工具分课教学，第一课未提供文件执行隔离能力。

遵循根目录 Mini DeerFlow 教学原则，参考代码与讲义必须有详细中文说明。

阶段 6 摘要入口为 `middleware/summarization.py`，由 lead_agent/agent.py 注入
摘要模型后经 guards.py 接入 create_agent。summary_text 是 ThreadState 的
覆盖字段；before_model 成功生成摘要后才返回消息删除与摘要更新。
wrap_model_call 请求级注入已有摘要，禁止重复写入消息历史或提升为系统指令。
摘要内部模型使用 TAG_NOSTREAM；GraphBubbleUp 和取消保持透传。

生产对应 summarization_middleware.py 与 durable_context_middleware.py。
教学边界及验收以 docs/teaching/stage-06-summarization.md 为准；不能将生产专有的
记忆钩子、分块、任务归档等未实现能力加入作业强制验收。

文档分类：docs/teaching/ 保存阶段教学、设计与配置讲义；docs/review/ 保存复习与面试整理。新增文档按用途归类，并更新 docs/README.md 导航；移动时同步修正相对源码链接。
