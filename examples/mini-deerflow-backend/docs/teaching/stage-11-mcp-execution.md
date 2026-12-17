# 第十一阶段第一课：普通 MCP 工具执行闭环

## 一、模块如何设计

MCP 将外部协议服务提供的工具转换成 Agent 工具。技能提供操作流程，子智能体提供任务委派，MCP 提供外部能力。三者可以组合，但连接对象、进程和锁都不应该写入 checkpoint。

例如用户要求计算 6×7：启动时发现 math 服务的 multiply 定义，注册为 mcp_math_multiply；模型给出 a=6、b=7；后端按可信身份获取 math 会话，远端执行并返回 42；adapter 规范化结果，ToolNode 生成配对的 ToolMessage，模型继续回答。

采用三层职责：config.py 校验配置，client.py 转换 adapter 连接参数，runtime.py 管理发现、工具包装、身份会话与取消排空。Gateway 只编排初始化，不承担协议细节。

生产对照见 [设计讲义](stage-11-mcp-design.md)，特别是 DeerFlow mcp/client.py、tools.py 的 call_with_persistent_session 和 session_pool.py。这里使用相同的 langchain-mcp-adapters 和 MCP SDK，不自造 JSON-RPC 协议。

## 二、从哪里开始看

1. [config.example.yaml](../../config.example.yaml) 的 mcp 节、[统一配置中的 MCPConfig](../../harness/mini_deerflow/config.py) 和 [单台服务器 MCPServerConfig](../../harness/mini_deerflow/mcp/config.py)：参数边界。
2. [client.py](../../harness/mini_deerflow/mcp/client.py)：已校验配置转换为 adapter 参数。
3. [runtime.py](../../harness/mini_deerflow/mcp/runtime.py) 的 discover → _wrap → _call/_execute → _owner → _retire/aclose。
4. [app.py](../../app/gateway/app.py) 的 _init_mcp 与 lifespan：启动和退出顺序。
5. [demo_server.py](../../harness/mini_deerflow/mcp/demo_server.py)：用 FastMCP 声明协议服务，和普通本地工具的差别。
6. [test_mcp.py](../../tests/test_mcp.py)：本地真实子进程协议调用，不依赖在线模型。

## 三、配置与工具发现

默认 servers 为空，既不连接远端，也不启动进程。操作员在 config.yaml 中显式添加服务：

```yaml
mcp:
  init_timeout_seconds: 15.0
  call_timeout_seconds: 60.0
  max_sessions: 64
  servers:
    math:
      transport: stdio
      command: python
      args: ["-m", "mini_deerflow.mcp.demo_server"]
```

先在 Mini DeerFlow Backend 根目录 uv sync，再用 uv run python -m app.cli 启动。这样子进程的 python 来自项目环境，能够导入已安装的 mini_deerflow。也可把 command 写成项目 .venv/Scripts/python.exe 的绝对路径，避免 PATH 选错解释器。不要覆盖现有本地配置中的模型、数据库设置，只合并 mcp 节。

HTTP 配置使用 transport: http 与 url: http://127.0.0.1:端口/mcp；旧 SSE 使用 transport: sse 与服务端实际 SSE 地址。它们不能同时设置 command 或 args。第一课不提供 HTTP 凭据配置。

发现期间临时进入 client.session，调用 list_tools 并转换定义，随后退出发现连接。此连接不借给后续工具。发现失败阻止 Gateway 启动，并由退出栈关闭之前的资源。

工具名为 mcp_{server}_{remote_name}，仅允许安全标识字符，最长 64 字符，重名拒绝。工具参数必须是对象 schema，不能占用框架保留字段 runtime。首次打开身份会话时重新发现并核对名称和参数 schema；变化后拒绝旧绑定，要求重启，不把新定义偷偷混入旧 Agent。

## 四、为什么定义缓存与会话必须分开

定义缓存回答“模型能调用什么”：名称、说明、参数 schema。会话缓存回答“真实调用用哪条连接”：按 user_id、thread_id、server 组合复用。

同一用户同一线程连续调用，复用进程和会话；不同用户即使 thread_id 相同也分开。身份来自 ToolRuntime.context，不能由模型声明。本课尚无认证服务，这种身份作用域不等于完成了登录授权。

stdio 会话的 cwd 和临时目录使用该身份的 workspace；启动发现连接还没有会话身份，运行在 Gateway 的启动工作目录，不提供文件工具权限保证。MCP 进程属于宿主机进程，cwd 不是隔离边界；普通 HTTP MCP 同样不受 LocalSandbox 路径检查保护。

缓存达到 max_sessions 后明确拒绝新会话，不无界创建进程。本课不提供空闲淘汰、线程删除联动和运行中配置失效，缓存连接在错误、取消或服务关闭时退休；增加这些能力属于后续课次。

## 五、会话 owner Task 为什么重要

MCP SDK 的上下文可能持有 AnyIO TaskGroup/cancel scope，必须在创建它的 Task 内退出。不能在 lifespan 用 enter_async_context 创建会话，再在其他清理 Task 中退出。

本课 _owner 独占 async with client.session：初始化后通过 ready 交出可调用工具，再 await stop.wait() 保持上下文存活；_retire 设置 stop 并等待 owner 真正退出。初始化卡住时取消 owner，也由其自身清理上下文。AsyncExitStack 登记的是 MCPRuntime.aclose，而不是直接接管各 SDK 会话的上下文。

同一会话通过 Lock 串行调用，避免一个调用失败退休连接时，破坏同一会话内其他正在执行的调用。不同身份会话仍可并发。

## 六、同步、子循环与取消

主 Agent 的异步工具在 Gateway 循环执行。子 Agent 有自己的事件循环，不能直接 await Gateway 的锁或 ClientSession，所以 _across 将真实调用提交回 Gateway，使用 concurrent Future 接收完成通知。

Windows 有一个例外：CLI 为 PostgreSQL 使用 Selector 循环，但 stdio 子进程需要 Proactor。此时 MCPRuntime 自动启动专属 Proactor 线程，发现、连接与协议调用统一在该循环执行；Gateway 和子图都通过同一桥接入口借用它。退出时先关闭会话，再停止 MCP 循环并 join 线程。默认无服务器时不启动该线程。

同步工具在线程中使用相同桥接方法并等待结果；若在 Gateway 循环同步阻塞，立即拒绝以避免死锁。

取消顺序：调用方取消 → 取消 Gateway 的真实调用 Task → 协议调用退出 → 退休连接并等待 owner 清理 → 完成跨线程通知 → 继续传播原取消。shield 只保护等待对象不被提前取消，不意味着业务不取消；await_drained 负责等待清理真正结束。

调用超时不自动重试，因为远端可能已产生副作用。工具异常继续交给既有 ToolErrorHandlingMiddleware，取消和图控制信号不转换成普通成功结果。返回值保留 adapter 的 content/artifact，ToolNode 负责配对 ToolMessage。

## 七、Gateway 生命周期与配置快照

初始化：存储 → Bridge → Provider → MCP → SubagentRuntime → RunManager。

退出：RunManager → SubagentRuntime → MCP → Provider → Bridge → 存储。先排空执行，再关闭它们借用的协议服务。MCPRuntime 自身也跟踪在途调用，独立关闭时先取消并排空，再关闭连接。

mcp 属于启动快照，修改后重启。ReloadingAgentRuntime 对比 mcp 配置并提示，但不会拿新配置连接复用旧工具闭包。完整生产热更新要处理发现版本、会话失效、旧图所有权，本课尚未实现。

## 八、本课范围

已接入普通 stdio、Streamable HTTP 和旧 SSE 的 adapter 通路、工具发现与注册、身份会话、同步/异步桥接及关闭。真实协议验证使用本地 stdio；HTTP/SSE 的外部服务与线上模型没有实测。

未实现 OAuth、个人 MCP、请求级 headers、沙箱 MCP 路由、文件产物 URI 重写、延迟工具搜索、持久后台 MCP 任务、连接空闲淘汰与多进程失效。生产接口很多，本课只要求已提供 Mini DeerFlow Backend 与讲义明确覆盖的普通工具闭环。

## 九、本轮验证

当前作业全量检查：74 通过、1 跳过；Ruff 与格式检查通过。
使用作业自身 .venv，按模块方式启动真实 stdio 服务，在 Windows Selector
循环下完成 6×7=42，并确认会话和专属 Proactor 线程均已关闭。依赖与锁文件已同步。
本地真实 stdio 验证覆盖 Agent 工厂的完整中间件调用、消息配对、会话复用、
不同用户隔离、同步桥接，以及 Windows Selector 下的专属 Proactor 线程退出。
替身检查覆盖调用取消、子循环取消、超时、初始化卡住、关闭在途调用，
以及 Gateway 发现失败与正常退出的依赖顺序。没有进行在线模型或远端 HTTP/SSE 实测。


## Windows CLI 的循环选择补充

新版 Uvicorn 使用显式 loop_factory，单独设置 WindowsSelectorEventLoopPolicy 不能保证生效。CLI 现显式传入 app.gateway.event_loop:create_event_loop，Windows 无论 reload 是否开启都创建 Selector，stdio MCP 再按需使用专属 Proactor。此工厂兼容当前锁定的 Uvicorn，声明最低版本为0.54。此检查验证循环类型，不代表已连接 PostgreSQL 实测。
