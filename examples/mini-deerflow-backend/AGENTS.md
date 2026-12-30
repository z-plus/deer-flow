# Mini DeerFlow 作业约定

长期记忆已升级并同步：local.py 适配生产 DeerMem 快照，vendor 来源哈希/AST 验证。
用户目录统一 users/{identity_key(user_id)}/memory，与 threads 共用父目录。宿主路径
适配同时限制全量索引范围、校验哈希归属；其他生产算法保持一致，快照测试归一化差异。
旧原始ID目录用 scripts/migrate_memory_layout.py 停服后显式迁移并校验 ZIP 备份。
摘要 JSON + 事实 MD，生产修订/恢复日志，可重建 FTS5 与回退；结构化更新复用
生产门禁、纠正、强化、审查、整合、容量策略和有界内存水位。
Gateway _init_memory 创建并登记关闭；runtime/agent_runtime.py 重建图复用共享服务，
memory 配置使用启动快照。主图采集与冻结用户级 HumanMessage，子图不接入采集。
摘要成功提交前捕获旧素材，关闭功能后清除旧 checkpoint 记忆提示，保留用户历史。
保留主工具审批及凭据配置，生产私有参数放 backend_config；旧平铺规则移除。
旧教学文件停服后显式迁移；未声称完整 Gateway 多 worker、抗崩溃队列或 PII。
详见 docs/teaching/stage-12-long-term-memory.md。

主工具审批仅在 make_lead_agent 安装，子图 _build_middleware 默认不安装。
RunManager 创建 ApprovalHandle 注入主 context，request/auto 模式固定到本次运行；
只读例外由 tool_approval 配置，task 明确不审批。ApprovalService 先发布决定再唤醒，
绑定准确参数副本/fingerprint 与 owner。waiting_approval 保持活跃，不发 completed/end；
每条审批发布 pending 后用单调时钟计时，期限取自 Run 的配置快照。超时经同一把锁提交拒绝，审批接口核对截止时间。
停止/关闭时取消等待并排空。仅当前进程可决定，重启不重放业务，历史卡片失效。
原 Skills、审计、路径、读后写、预算保护保留，详见 docs/review/main-tool-approval.md。

阶段12第一课已同步：HTTP 默认认证，无客户端 user_id 或匿名回退。身份由
JWT Cookie 验签和 UserStore 状态/版本确认，再做 Thread/Run/SSE 的 owner 检查。
账号复用统一数据库；auth 为启动快照。密钥只保存工作根 auth/jwt_secret，
不可输出或提交。前端自动恢复 Cookie 会话，写请求附 CSRF，退出清空私有状态。
旧 local-user 数据不自动转移；本机旧记录仅明确确认后导入，并清除服务器引用。
详见 docs/teaching/stage-12-trusted-identity.md；长期记忆见第二课讲义。
用户指定扩展：密码最少6位；allow_default_login 可显式签发固定 local-user
默认会话（mode=default），不创建用户行、不迁移数据，不允许模型选择其他身份。
模板默认关闭，关闭后旧默认令牌也拒绝；此开关不取消后续 Cookie/CSRF/owner 校验。

第十一阶段普通 MCP 已从 Teacher 同步：mcp/config.py 校验、client.py 转换参数、
runtime.py 负责发现与身份会话。Gateway 在 MCP 后注册子运行时与 Manager，
退出时先排空执行，再关闭 MCP。SDK 上下文在同一 owner Task 内创建和退出。
Windows Selector 下使用专属 Proactor 线程，关闭时 join，避免 stdio 不兼容。
mcp 为启动快照，修改需重启；边界见 docs/teaching/stage-11-mcp-execution.md。
Windows 循环由 CLI 显式指定 app.gateway.event_loop 工厂，reload 与非 reload
均使用 Selector；不能仅设置全局 policy 后假定 Uvicorn 会遵循它。

第十阶段任务事件已同步：Executor 从 values 采集全部新增步骤，父 task
观察加锁快照。SSE 为 custom/data.type=task_*；Gateway Run 级发布入口与
独立图 custom writer 二选一，取消先排空再发终态。usage 为累计快照，
不得再次加到父预算。步骤显示截断不修改真实上下文，见 docs/teaching/stage-10-task-events.md。

对话目录与展示事件由数据库作为事实来源，禁止恢复 localStorage 写入。
旧浏览器记录只读迁移，HTTP 确认后才能删除；失败不得清空原记录。
数据库模式通过 ConversationStore + DatabaseStreamBridge 保存/重放事件，
运行登记与用户输入同事务；checkpoint 与展示历史各自独立。
实现范围、接口与历史中断处理见 docs/teaching/stage-08-conversations.md。

统一数据库后端通过 database.backend 选择 memory/sqlite/postgres，同时控制
RunStore 与 checkpoint。连接由 persistence/provider.py 的异步上下文持有，
Gateway 排空 RunManager 后才释放；database 变化需重启，不热切换连接。
SQL 实现与 SQLite 实测范围见 docs/teaching/stage-08-database-backends.md；不要将
元数据/状态落库描述为已经实现事件持久化、任务续跑或分布式任务接管。

遵循仓库根目录 Mini DeerFlow 教学原则。代码注释使用中文；不把未实现的
生产能力作为已完成能力，不自动用其他循环/摘要组件替代既有语义。

Vue 子任务进度入口为 frontend/src/App.vue 的 custom 处理，状态合并位于
subtasks.js，展示位于 SubagentCard.vue。实时与数据库重放共用入口；用量快照
替换，不加入会话汇总第二次；终态不得被旧 running 覆盖。

统一操作员配置位于项目根 config.yaml，示例 config.example.yaml 可提交。
harness/mini_deerflow/config.py 按绝对路径和 mtime_ns/size/inode 缓存。
harness/mini_deerflow/runtime/agent_runtime.py 每 Run 选配置快照，中间件变化才重建 create_agent
图；既有 Run 保持原图。Gateway 启动时创建共享 Provider、模型与 checkpointer，
model/sandbox 变更需重启，不能在线切换。入口与限制见 docs/teaching/configuration.md。

模型名称和中间件策略不再读取旧 MINI_DEERFLOW_* 环境变量；当前模型凭据
保留 .env 的 API_KEY/BASE_URL 接入。不要读取或输出真实凭据，不提交本地配置。
修改运行参数需同步模板与讲义；本作业不强制新增测试类，但应验证实际调用链。

文档分类：docs/teaching/ 保存阶段教学、设计与配置讲义；docs/review/ 保存复习与面试整理。新增文档按用途归类，并更新 docs/README.md 导航；移动时同步修正相对源码链接。
