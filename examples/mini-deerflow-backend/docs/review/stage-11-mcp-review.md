# 第十一阶段复习：MCP 工具、会话与异步生命周期

## 一、模块设计：先分清三个对象

MCP 接入把外部服务的能力转换为 Agent 工具。模型只选择工具并填写业务参数，后端负责连接、身份、协议与清理。

| 对象 | 职责 | 保存位置 |
| --- | --- | --- |
| 工具定义 | 名称、说明、JSON Schema，告诉模型可以调用什么 | Agent 工具列表与定义快照 |
| MCPRuntime | 管发现、身份会话、调度、取消和关闭 | Gateway 的 app.state |
| MCP 会话 | 真正的连接/子进程及绑定它的 adapter 工具 | runtime 内存缓存，禁止写 checkpoint |

Skills 提供操作流程，Subagent 提供任务委派，MCP 提供外部工具；三者不互相替代。MCP 连接工作目录也不等于操作系统沙箱。

生产对照：[client.py](../../../../backend/packages/harness/deerflow/mcp/client.py)、[tools.py](../../../../backend/packages/harness/deerflow/mcp/tools.py)、[session_pool.py](../../../../backend/packages/harness/deerflow/mcp/session_pool.py)、[cache.py](../../../../backend/packages/harness/deerflow/mcp/cache.py)。本课沿用 adapter、身份作用域、owner Task 及显式关闭的核心思路；未复制完整生产缓存失效与路由体系。

## 二、具体例子：模型计算 6×7

```text
lifespan 创建 MCPRuntime
  → discover 临时连接 math，发现 multiply(a,b)
  → 校验并包装为 mcp_math_multiply，关闭发现连接
  → 与本地工具合并，创建 Agent

模型返回 mcp_math_multiply(a=6,b=7)
  → ToolNode 找到已注册的 StructuredTool
  → 执行其 coroutine=acall，并隐藏注入 ToolRuntime
  → acall 从可信 context 取得 user_id/thread_id
  → _call 登记协议调用 Task
  → _execute 查找 (user_id,thread_id,server) 会话
  → 首次创建 _owner，等待 ready；以后复用
  → adapter 工具 coroutine → session.call_tool("multiply", {a:6,b:7})
  → MCP 服务返回 42
  → adapter 规范化 content/artifact
  → ToolNode 构造配对 ToolMessage，主 Agent 继续回答
```

智能体并不直接取得 app.state.mcp_runtime。关键是闭包：_wrap 创建 acall 时记住了 self、server 和远端工具原名。工具注册后，框架调用 acall，自然就进入了对应的 MCPRuntime。

注意两个 runtime：self 是 MCPRuntime 服务，acall 的 runtime 参数是 ToolRuntime 调用上下文，二者不同。

## 三、源码阅读顺序

1. [统一配置中的 MCPConfig](../../harness/mini_deerflow/config.py)：servers、初始化超时、调用超时和容量。单台 [MCPServerConfig](../../harness/mini_deerflow/mcp/config.py) 校验 transport 与 command/args/url。
2. [client.py](../../harness/mini_deerflow/mcp/client.py)：转换连接参数，不在此启动进程。
3. [runtime.py](../../harness/mini_deerflow/mcp/runtime.py)：discover/_discover → _wrap → _call/_execute → _owner/_retire → aclose。
4. [app.py](../../app/gateway/app.py)：_init_mcp 登记退出责任，发现并合并工具，再初始化子图与主图。
5. [agent_runtime.py](../../harness/mini_deerflow/runtime/agent_runtime.py)：MCP 启动快照，修改后提示重启。
6. [event_loop.py](../../app/gateway/event_loop.py) 与 [CLI](../../app/cli.py)：Windows 显式循环工厂。

## 四、发现连接为什么不能直接拿来调用

发现时尚未进入某个用户/thread 的业务调用。临时 session 只完成协议初始化和 list_tools，退出上下文后关闭。

不能把绑定这个临时连接的工具直接注册后长期使用。本实现通过 _wrap 创建自己的工具入口；真正调用时，由 _owner 为身份建立新会话，再用 load_mcp_tools(session) 绑定可用工具。

调用会话的工具名/参数 schema 要与启动快照一致，否则拒绝旧绑定并要求重启。工具导出名带服务器前缀；检查非法名称、重名、长度及保留参数 runtime，避免不可信定义直接污染工具清单。

## 五、asyncio 重点：循环、Task 与两种 Future

| 概念 | 本课含义 |
| --- | --- |
| 事件循环 | 调度协程、等待 I/O 完成、恢复任务的运行设施 |
| Task | 交给某个循环执行的一次协程任务 |
| asyncio.Future | 属于某个循环的一次性结果通知，例如 entry.ready |
| concurrent.futures.Future | 可跨线程传递结果，例如启动 ready 与调用 receipt |

get_running_loop 获取当前循环，不创建循环。new_event_loop/ProactorEventLoop 创建循环，run_forever 才让它持续运行。创建工作线程与创建循环也不是同一件事。

wrap_future 把 concurrent Future 桥接为当前循环可 await 的 Future；真正发通知的是 set_result/set_exception。启动 ready 只表示 MCP 循环已启动，不表示服务已连接或工具已完成。

await 暂停当前协程，让循环继续处理其他工作；Future.result() 同步阻塞当前线程。所以 acall 用 await，call 将工作提交给资源循环后用 result 等待，不能在资源循环线程中阻塞等待自己执行的任务。

operation 是普通函数，但返回 _call 创建的协程对象。普通 def 不代表它返回的对象已经是结果；await operation() 才执行并等待异步结果。

_across 没有把当前协程搬到另一个循环：它用 call_soon_threadsafe 在目标循环创建新 Task，当前协程留在原循环等待跨线程通知。self.loop 可以是 Gateway，也可以是专属 MCP 循环。

## 六、Windows：Selector 与 Proactor

Selector 等待连接“可读/可写”；Proactor 等待提交的异步 I/O “完成”。Windows psycopg 异步路径需要 add_reader/add_writer，而 Proactor 不提供这些接口。Windows 的异步子进程与管道则由 Proactor 支持，stdio MCP 需要这项能力。

普通 HTTP/SSE MCP 不需要本地 stdio 子进程，因此没有同样的限制。Gateway 本来使用 Proactor 时也能复用它；本项目修复后的 Windows CLI 为兼容 PostgreSQL，一律显式创建 Selector，stdio MCP 再使用独立 Proactor 线程。

这次检查补齐了一个真实问题：新版 Uvicorn 使用显式 loop_factory，单独 set_event_loop_policy 不能保证运行循环是 Selector。此前 reload 开关可能改变 Uvicorn 的自动选择。现在 CLI 传 app.gateway.event_loop:create_event_loop，两种启动模式均按同一个明确约束创建循环，不借 reload 实现数据库兼容。

## 七、会话所有权与取消

缓存主键为 user_id/thread_id/server；不同用户同名 thread 也不共享会话。身份来自运行 context，不来自模型业务参数。但当前 HTTP 仍接受客户端身份声明，完整认证和所有权授权属于下一阶段。

每个 _Session 的四个重点字段：

- ready：owner 初始化完成后交出工具字典。
- stop：通知 owner 退出。
- lock：同一会话串行调用，不同会话可并发。
- owner：在同一 Task 内进入、退出 SDK 上下文。

ready 完成不代表 owner 完成。owner 必须继续等待 stop，才能让会话在两次工具调用之间保持存活。SDK 内部可能持有 AnyIO cancel scope，不能由另一个 Task 直接退出它的上下文。

取消顺序：取消真实调用 Task → 协议调用退出 → 退休会话 → 等 owner 退出 → 完成通知 → 传播原取消。cancel 只是发送请求；shield 只隔离自动取消，不代表业务不会取消；await_drained 等待关键收尾结束，不负责销毁事件循环。

真正关闭循环的是 loop.close，之前还要关闭 MCP 资源、停止调度、收尾异步生成器和线程池。退出时不能先 stop 循环，再期待已经停掉的循环执行资源清理。

## 八、配置、预算与边界

MCP 配置是启动快照；中间件热更新重建图时仍使用启动服务器配置与工具清单。定义缓存和连接缓存生命周期不同，后续热更新必须同时考虑版本、旧图与连接所有权。

初始化超时与调用超时不同；同会话等锁时间不属于工具调用超时。超时不自动重试，不保证远端副作用停止或回滚。工具返回普通错误沿现有中间件处理；取消继续传播。

max_sessions 包含初始化中和已就绪的身份会话。当前没有空闲淘汰，满容量拒绝创建新会话。MCP 普通服务调用本身不等于一次模型调用；模型 Token 由既有模型统计路径采集。

本课未实现 OAuth、个人凭据、完整文件产物 URI 重写、沙箱 MCP 路由、后台持久任务、延迟工具搜索和多进程配置失效，也不支持进程重启后恢复活会话。

## 九、面试自测

1. Agent 怎么找到 MCPRuntime？答闭包工具注册与框架按名称分派。
2. 工具发现成功为何不代表连接可长期使用？答临时会话已关闭，业务会话按身份另建。
3. 为什么 owner 要单独 Task？答 SDK 上下文和取消作用域必须在原 Task 退出。
4. wrap_future 是否创建新循环？不是，它桥接已有的跨线程完成通知。
5. 为何不能在事件循环内使用 result 等自己？会阻塞执行该任务的线程，导致死锁。
6. 为什么不超时自动重试？执行结果可能不明确，远端副作用可能已经发生。
7. 为什么修改 YAML 后还需重启？运行中工具闭包、定义快照和连接不能被局部配置替换。

## 十、验证口径

代码/格式检查、真实本地 MCP 子进程和脚本模型检查分别记录。没有在线模型、远端 HTTP/SSE 或 PostgreSQL 数据库联调时，不将本地检查描述为这些场景已实测。最终计数见本课执行讲义。
