# 第十一阶段第一课：MCP 工具接入设计

## 为什么接入 MCP

已有工具是本地 Python 函数，Skills 提供流程，Subagent 提供委派执行。MCP 则把外部服务提供的工具转换成 Agent 可调用的工具。模型仍看到工具名称、说明和参数 schema，由后端执行远端协议调用。

本阶段沿当前教学进度编号为十一，Mini DeerFlow Backend 的 learning_stages 已同步为第十阶段 Subagent、第十一阶段 MCP。

## DeerFlow 源码阅读顺序

1. [mcp/AGENTS.md](../../../../backend/packages/harness/deerflow/mcp/AGENTS.md)：真实能力边界，特别是连接池、配置失效与所有权。
2. [client.py](../../../../backend/packages/harness/deerflow/mcp/client.py)：把服务器配置转换成 adapter 连接参数。
3. [tools.py](../../../../backend/packages/harness/deerflow/mcp/tools.py)：发现与包装远端工具，校验工具名称，转换调用结果，接入运行时信息。
4. [cache.py](../../../../backend/packages/harness/deerflow/mcp/cache.py)：缓存发现结果，配置变化时失效，避免旧发现结果覆盖新配置。
5. [session_pool.py](../../../../backend/packages/harness/deerflow/mcp/session_pool.py)：会话复用、运行作用域与资源释放。

## 本课实现边界

先在 Mini DeerFlow Backend 实现普通 MCP 工具的配置、发现、Agent 注册与调用闭环，资源统一纳入 AsyncExitStack；首次提供本地可运行的服务验证。连接错误、调用错误和取消需要沿现有工具处理链传播。禁止直接把任意远端定义无校验地注入模型工具清单。

流程：读取服务器配置 → 创建客户端与资源所有者 → 发现并校验工具 → 合并本地工具并检查重名 → 工厂创建 Agent → 模型选择工具 → adapter 调用服务 → 结果作为 ToolMessage 返回 → 退出时关闭资源。

缓存与会话是不同概念：缓存保存发现的工具定义；会话持有真实连接或进程。刷新 schema 不能遗留旧连接，也不能让旧工具对象意外使用新配置。实现前需明确服务器配置快照及会话作用域。

生产版还包含 OAuth、个人连接、沙箱路由、后台持久任务、多进程失效等。本课先不实现这些能力，不宣称已完整复制生产 MCP。MCP 调用外部服务也不自动获得 LocalSandbox 的隔离。

Mini DeerFlow Backend 已实现本课普通 MCP 闭环，详见 [实现讲义](stage-11-mcp-execution.md)。已同步到当前作业。
