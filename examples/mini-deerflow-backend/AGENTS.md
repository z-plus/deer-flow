# Mini DeerFlow 作业约定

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
