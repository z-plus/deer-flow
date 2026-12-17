# 第十阶段复习：Subagent 设计、执行链路与资源生命周期

后续进度：Gateway 已完成 [AsyncExitStack 重构](stage-10-exit-stack-review.md)。本文第十节保留当时的设计讨论，当前源码以新讲义为准。

本文对应当前作业中的普通 general-purpose 委派实现，覆盖模块设计、真实调用流程、关键异步 API、取消与资源关闭。最后记录 AsyncExitStack 的后续改造方案，明确区分已经完成和计划中的能力。

## 一、模块设计思路

Lead Agent 面向用户理解目标、分配任务、核对与汇总；Subagent 接收一个明确的子任务，在独立消息上下文中运行模型和工具，再交回结果。

适合委派的是有实质专长收益、上下文隔离收益或可独立并行的工作。两个子任务有先后依赖，或者要修改同一批文件时，不能仅为并行而拆开。

| 概念 | 含义 |
| --- | --- |
| Skill | 可复用的流程说明与参考材料，本身不执行 |
| Subagent | 真正执行模型和工具的子 Agent |
| asyncio.Task | Python 调度协程执行的对象 |
| 线程 | 本课为子执行循环提供运行位置 |
| 进程 | 本课没有为每个子任务创建独立进程 |

Skill 可以被子 Agent 使用；asyncio.Task 可以承载子执行。但它们不是同一种东西。隔离消息上下文也不等于操作系统级隔离。

## 二、四个文件怎样分工

### config.py：定义角色

[源码](../../harness/mini_deerflow/subagents/config.py) 中的 SubagentConfig 包含 name、description 和 system_prompt。当前只提供 general-purpose，未知名称报错。

角色提示词要求子 Agent 只完成明确任务、返回结论与未完成事项、不向用户提问、不继续委派。禁止递归除了提示要求，还有 Executor 删除 task 工具的程序约束。

超时、并发数等运行策略放在统一配置模块中的 SubagentsConfig，不与角色配置混为一类。

### task_tool.py：主 Agent 的工具入口

[源码](../../harness/mini_deerflow/subagents/task_tool.py) 的 create_task_tool 接收服务端依赖：运行时、配置、子工具候选清单、技能目录与模型工厂。

内部 submit 负责校验任务、查找角色、取得父运行身份、检查本次 Run 的委派次数、深拷贝已加载技能引用并过滤子工具，然后创建 Executor 并调用 Runtime.submit。

模型只填写 prompt 和 subagent_type。ToolRuntime 由框架注入，模型不能通过参数指定任意用户身份。父 Sandbox 租约、Token 预算字典和文件读取证据都不复制给子 context。

```python
return StructuredTool.from_function(task, coroutine=atask)
```

这行把同步 task 与异步 atask 包装成一个工具对象。模型只看见一个 task 工具；同步 invoke 走 task，异步 ainvoke 走 atask。函数签名生成参数 schema，文档字符串生成说明，ToolRuntime 参数被框架隐藏注入。这行只创建工具定义，不立即执行任务。

最终通过 ToolMessage 返回结构化结果，tool_call_id 与父模型原来的 task 调用配对。

### executor.py：构建并运行子 Agent

[源码](../../harness/mini_deerflow/subagents/executor.py) 包含状态、结果、轮次中间件和执行器。

SubagentExecutor.run 创建子模型，组装中间件，使用 create_agent 构建子图，再通过 ainvoke 执行。初始消息只有明确的 HumanMessage(prompt)，同时传入父已加载技能的轻量引用。

子图 checkpointer=False，不把完整子消息写进父 checkpoint；父图保存 task 的最终工具结果。当前没有实现独立子对话续跑。

finally 中保存子用量与停止原因，释放子 Sandbox 租约并关闭子模型客户端。正常、失败和取消都必须走资源清理；不能依赖图的 after_agent 一定执行。

### runtime.py：调度与生命周期

[源码](../../harness/mini_deerflow/subagents/runtime.py) 管理一个独立线程中的事件循环。它负责提交、并发容量、超时、活动执行登记、取消、完成通知和停止排空，不负责解释业务任务内容。

Runtime 管“在哪执行、何时执行、怎么停止”；Executor 管“子 Agent 怎样构建和完成任务”。

## 三、从启动到结果回传

```text
lifespan 初始化存储、Sandbox、主模型、工具与技能目录
    ↓
SubagentRuntime.start 启动后台线程和独立事件循环
    ↓
create_task_tool 注册一个 task 工具，主 Agent 可调用
    ↓
主 Agent 发出 task 调用
    ↓
task_tool 校验输入与运行身份，创建 Executor
    ↓
Runtime.submit 登记 Execution 并提交调度回调
    ↓
子循环创建 asyncio.Task，等待 Semaphore 容量
    ↓
Executor.run 创建模型和子图，执行模型与工具
    ↓
清理租约与模型连接，确定状态，发送 done 通知
    ↓
task_tool 包装配对 ToolMessage
    ↓
主 Agent 使用结果继续汇总
```

start 启动的是执行环境，不是立即创建一个子 Agent。事件循环在空闲时等待，真正的子模型和子图在委派执行时创建。

## 四、_boot 中的 asyncio API

```python
loop = asyncio.new_event_loop()
asyncio.set_event_loop(loop)
self._loop = loop
self._capacity = asyncio.Semaphore(self.maximum)
loop.call_soon(ready.set_result, None)
try:
    loop.run_forever()
finally:
    loop.run_until_complete(loop.shutdown_asyncgens())
    loop.run_until_complete(loop.shutdown_default_executor())
    loop.close()
```

| API | 当前代码中的用途 |
| --- | --- |
| new_event_loop | 创建尚未运行的事件循环 |
| set_event_loop | 将循环设为当前后台线程的默认循环，不替换 Gateway 的循环 |
| Semaphore | 限制同时进入执行区的子任务数，不创建线程 |
| call_soon | 安排下一次调度执行回调，这里在循环运行后通知启动完成 |
| run_forever | 持续调度，直到收到 loop.stop |
| run_until_complete | 驱动循环直到指定清理协程完成 |
| shutdown_asyncgens | 关闭仍需清理的异步生成器 |
| shutdown_default_executor | 等待该循环默认线程池收尾，例如 to_thread 背后的工作 |
| close | 最后释放循环资源，不替代子任务排空 |

Gateway 通过 wrap_future 等待 ready 通知；start 不会等到后台线程退出才返回。线程会持续服务，直到 stop。

## 五、线程、Task 与 Future 的关系

Execution.task 是子循环中的 asyncio.Task；Execution.done 是 concurrent.futures.Future，作为跨线程完成通知。二者不能互相替代。

submit 用 call_soon_threadsafe 向子循环发送回调，在所属循环内创建 Task。不能从 Gateway 线程直接操作另一个循环的 Task。

异步父工具用 asyncio.wrap_future 桥接 done 并 await；同步父工具用 done.result() 阻塞当前调用线程。子图没有 task 工具，避免在子循环里阻塞等待它自己执行。

提交使用全新的 contextvars.Context，避免无意继承父图的回调、流写入器或其他跨循环对象。身份、任务和技能引用显式传递。

## 六、recursion_limit 与 max_turns

max_turns 统计子模型响应轮数；recursion_limit 限制 LangGraph 的执行 superstep，不是 Python 函数递归深度。

示意流程：

```text
before_model → 模型决定调用工具 → after_model → 工具
before_model → 模型给出答案 → after_model
```

模型响应了两次，所以是两 turns。但图还执行了中间件和工具步骤；具体 superstep 数由图结构决定，不能固定套用这个示意数量。增加中间件可能增加图步骤，但不必增加模型响应次数。

| 限制 | 解决的问题 |
| --- | --- |
| max_turns | 子模型最多响应多少轮 |
| recursion_limit | 图整体不能无限执行的额外安全阀 |
| 循环检测 | 是否重复出现无效的工具调用模式 |
| timeout_seconds | 等待容量和执行耗时是否超过允许时间 |
| max_concurrent | 同时真正执行多少个子任务 |
| max_total_per_run | 父 Run 最多尝试委派多少次 |

当前 max_turns 由 after_model 计数；达到上限且还有工具请求时清除调用，保留部分文本并标记 turn_capped。recursion_limit=10000 是独立安全阀，触发时记录 graph_capped；不能宣传它是生产动态轮次换算算法。

## 七、身份、技能与模型边界

服务端 task_id 是新生成的执行 UUID；external_task_id 是模型 tool_call_id。提供方调用 ID 可能在不同父 Run 重复，不能用作全局执行身份。

子 Agent 继承 user_id/thread_id，重新获取自己的 Sandbox 引用。它和父 Run 可能访问同一工作空间，但不复用父租约。因此消息隔离不等于文件冲突隔离。

父 skill_context 深拷贝后进入子初始状态，按可信目录重新核对。父技能工具范围也先过滤子工具，不能借 task 恢复被移除的能力；task 本身始终从子工具里删除。

子模型必须创建新客户端，避免将父循环已使用的异步连接跨循环复用；模型配置与凭据要和父模型一致。本项目模型工厂需要 app_config=credentials，不能只复制 Teacher 的调用形式而漏掉作业自己的凭据接口。

## 八、取消、超时与终态

```text
父 Run 取消
  → wait 收到 CancelledError
  → Runtime.cancel 向子循环发取消
  → 子执行器进入 finally
  → 等待租约释放、模型关闭
  → done 发出真正完成通知
  → 父取消继续传播
```

shield 保护完成通知不被父取消提前置为 cancelled；await_drained 负责重复取消下仍等清理完成。它们不强杀线程、不回滚文件，也不自动关闭所有依赖。

不能直接 cancel done Future 当作取消执行，否则调用方可能已认为结束，子任务却仍在模型请求或写文件。

wait_for 超时会取消内部 work 并等待其清理，本课超时包含等待容量的时间，因此实际返回可能晚于超时点，延迟部分来自必要收尾。

状态包括 pending、running、completed、failed、cancelled、timed_out。状态与 stop_reason 分开；达到预算但仍有可用部分结果，可以 completed 并带限制原因。finish 只允许首次终态写入，避免取消覆盖成功。

## 九、lifespan 为什么必须关闭 Runtime

当前依赖顺序是：

```text
先排空 RunManager
→ 停止并排空 SubagentRuntime，等待线程退出
→ 关闭 Sandbox Provider
→ 关闭事件桥和存储
```

如果忘记 stop，HTTP 请求仍可能成功，但退出 lifespan 后子线程继续存活。若先关闭 Provider，再结束子执行，子清理可能访问已关闭资源。因此不能只以“能得到答案”判断生命周期完整。

## 十、AsyncExitStack：后续改造思路，当前尚未改造

异步上下文管理器把获取和释放封装在一起，内部通常仍依靠 finally。它不是无需处理取消的特殊关闭机制。

AsyncExitStack 适合资源较多、部分按配置创建的场景，当前生产 [gateway/deps.py](../../../../backend/app/gateway/deps.py) 使用它管理相关资源。

| API | 作用 |
| --- | --- |
| await stack.enter_async_context(cm) | 进入异步上下文并登记退出 |
| stack.push_async_callback(func, ...) | 登记异步关闭函数 |
| stack.callback(func, ...) | 登记同步关闭函数 |

退出按后登记先关闭。下面仅示意当前项目的潜在重构，不是已完成源码：

```python
async with AsyncExitStack() as stack:
    storage = await stack.enter_async_context(open_storage(config.database))
    # 假设资源在这里分别完成创建：
    stack.push_async_callback(bridge.close)
    stack.callback(shutdown_sandbox_provider)

    await subagents.start()
    stack.push_async_callback(subagents.stop)

    async def close_manager():
        await drain_close(manager.aclose())

    stack.push_async_callback(close_manager)
    yield
```

close_manager 在退出时才创建并等待 aclose 协程，不能在注册回调时提前创建一个未等待的协程对象。上例省略了具体资源创建代码，表达登记顺序；实际还需按获取顺序处理启动中途失败。

主要改造点在 Gateway，Executor 的业务执行基本不变。必须保留 stop/aclose 中的排空保护；AsyncExitStack 只组织顺序，不自动解决取消问题。若资源 start 在一半失败，未完成进入上下文，组件自身仍负责清理部分初始化状态。

## 十一、当前能力和限制

已接通普通委派、独立循环与消息、工具和技能约束、结果配对、子用量回传、轮次与容量限制、超时、父取消与服务停止排空。

subagents 及子工具内部捕获的配置为启动快照，修改后重启；主图已有部分参数热更新不等于父子配置全量热切换。

子用量保存在 subagent_result.token_usage，尚未并入父 Run 最终 token_usage 或共享预算。父图完整输出不等于已统计全部父子账单。

前端进度卡片、专用 task_* 流、持久批处理、用户可管理角色、跨进程恢复、完整报告证据及 RemoteSandbox 均留待后续。

## 十二、源码阅读顺序与面试自测

依次阅读：[角色配置](../../harness/mini_deerflow/subagents/config.py) → [task 工具](../../harness/mini_deerflow/subagents/task_tool.py) → [执行器](../../harness/mini_deerflow/subagents/executor.py) → [运行时](../../harness/mini_deerflow/subagents/runtime.py) → [Gateway](../../app/gateway/app.py) → [统一配置](../../harness/mini_deerflow/config.py) → [主图重载](../../harness/mini_deerflow/runtime/agent_runtime.py)。

生产对照：[task_tool](../../../../backend/packages/harness/deerflow/tools/builtins/task_tool.py)、[executor](../../../../backend/packages/harness/deerflow/subagents/executor.py)、[runtime](../../../../backend/packages/harness/deerflow/subagents/runtime.py)、[turn_budget](../../../../backend/packages/harness/deerflow/subagents/turn_budget.py)。

自测问题：

1. 为什么 Skill 不等于 Subagent，Subagent 不等于 asyncio.Task？
2. Runtime 与 Executor 分别管理什么？
3. 为什么启动时只创建执行环境，模型在子任务执行时创建？
4. 为什么服务端执行 ID 与模型 tool_call_id 分开？
5. 为什么独立上下文仍可能修改同一文件？
6. 为什么 shield 必须与显式取消、排空一起使用？
7. 为什么 recursion_limit 不能当 max_turns？
8. 为什么 AsyncExitStack 不能替代组件自己的取消清理语义？

当前验证包括作业已有测试，以及假模型驱动的真实父子图、文件产物、同步/异步、容量、超时、重复取消、HTTP 委派和线程关闭检查；没有调用在线模型，也没有据此宣称 PostgreSQL、远程沙箱或跨进程恢复已实测。
