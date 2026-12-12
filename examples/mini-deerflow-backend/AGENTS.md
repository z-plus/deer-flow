# Mini DeerFlow 作业约定

对话目录与展示事件由数据库作为事实来源，禁止恢复 localStorage 写入。
旧浏览器记录只读迁移，HTTP 确认后才能删除；失败不得清空原记录。
数据库模式通过 ConversationStore + DatabaseStreamBridge 保存/重放事件，
运行登记与用户输入同事务；checkpoint 与展示历史各自独立。
实现范围、接口与历史中断处理见 docs/stage-08-conversations.md。

统一数据库后端通过 database.backend 选择 memory/sqlite/postgres，同时控制
RunStore 与 checkpoint。连接由 persistence/provider.py 的异步上下文持有，
Gateway 排空 RunManager 后才释放；database 变化需重启，不热切换连接。
SQL 实现与 SQLite 实测范围见 docs/stage-08-database-backends.md；不要将
元数据/状态落库描述为已经实现事件持久化、任务续跑或分布式任务接管。

遵循仓库根目录 Mini DeerFlow 教学原则。代码注释使用中文；不把未实现的
生产能力作为已完成能力，不自动用其他循环/摘要组件替代既有语义。

统一操作员配置位于项目根 config.yaml，示例 config.example.yaml 可提交。
harness/mini_deerflow/config.py 按绝对路径和 mtime_ns/size/inode 缓存。
harness/mini_deerflow/runtime/agent_runtime.py 每 Run 选配置快照，中间件变化才重建 create_agent
图；既有 Run 保持原图。Gateway 启动时创建共享 Provider、模型与 checkpointer，
model/sandbox 变更需重启，不能在线切换。入口与限制见 docs/configuration.md。

模型名称和中间件策略不再读取旧 MINI_DEERFLOW_* 环境变量；当前模型凭据
保留 .env 的 API_KEY/BASE_URL 接入。不要读取或输出真实凭据，不提交本地配置。
修改运行参数需同步模板与讲义；本作业不强制新增测试类，但应验证实际调用链。
