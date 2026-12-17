# 第十阶段第二课：AsyncExitStack 与 Gateway 资源生命周期

## 一、设计思路

本课只重构 Teacher Gateway 的资源组织，不修改 Subagent 的业务执行。原来 lifespan 用多层 try/finally 表达关闭顺序；现在用 AsyncExitStack 记录清理责任，保持同样的依赖顺序，并覆盖初始化中途失败。

资源管理分两层：Gateway 决定“谁拥有资源、按什么顺序退出”；各组件决定“怎样真正停止并排空”。退出栈不会替 RunManager 取消任务，也不会替 SubagentRuntime 等待后台线程退出。

最先读 [app/gateway/app.py](../../app/gateway/app.py) 的 lifespan，再读同文件的 _close_resource，最后查看各组件的 aclose/stop。

初始化与登记已按职责封装为独立方法，lifespan 只保留下面的编排：

```python
async with AsyncExitStack() as stack:
    await _init_storage(app, stack)
    _init_stream_bridge(app, stack)
    _init_sandbox(app, stack)
    tools = _init_agent_dependencies(app)
    tools = await _init_subagents(app, stack, tools)
    _init_agent_runtime(app, tools)
    _init_run_manager(app, stack)
    yield
```

| 方法 | 封装内容 |
| --- | --- |
| _init_storage | 进入数据库上下文、登记退出、公开 Store 和 checkpointer |
| _init_stream_bridge | 选择数据库或内存事件桥，登记异步 close |
| _init_sandbox | 获取 Provider，登记同步关闭 |
| _init_agent_dependencies | 创建模型、技能目录和基础工具 |
| _init_subagents | 判断开关、登记 stop、等待 start、添加主图 task 工具 |
| _init_agent_runtime | 创建初始 Agent 与配置重载包装器 |
| _init_run_manager | 创建 Manager，最后登记 aclose |

需要等待异步启动或进入存储上下文的方法才使用 async/await，纯组装方法保持同步。所有方法共用 lifespan 的同一个 stack，不能各建一个局部栈并在方法返回时关闭，否则资源尚未开始服务就被释放。

_init_subagents 返回新的主图工具清单，不原地修改基础工具；子图得到的仍是基础工具副本。方法拆分不改变资源所有权、关闭顺序和启动快照。

## 二、为什么不能简单按创建顺序关闭

主 Run 执行和收尾依赖模型、子任务、Sandbox、事件桥与存储。如果先关数据库，主图的 checkpoint 或终态写入可能失败；如果先关 Sandbox，子任务清理可能仍持有它的租约。

因此本课的退出顺序是：

```text
RunManager.aclose：取消并排空主 Run
    ↓
SubagentRuntime.stop：兜底取消并排空子任务，等待线程退出
    ↓
shutdown_sandbox_provider：关闭 Provider
    ↓
bridge.close：关闭事件桥
    ↓
open_storage.__aexit__：关闭 checkpoint、Store、连接和引擎
```

AsyncExitStack 是后登记先退出，登记顺序必须反过来：

| 登记顺序 | 资源 | API | 退出顺序 |
| --- | --- | --- | --- |
| 1 | 存储上下文 | enter_async_context | 最后 |
| 2 | 事件桥 | push_async_callback | 第四 |
| 3 | Sandbox Provider | callback | 第三 |
| 4 | SubagentRuntime（启用时） | push_async_callback | 第二 |
| 5 | RunManager | push_async_callback | 第一 |

这也是事件桥从原来的较晚创建移到存储初始化之后的原因：它需要比执行服务更晚关闭。接口仍保存在 app.state，路由依旧按请求获取共享服务。

## 三、具体调用流程

```python
async with AsyncExitStack() as stack:
    storage = await stack.enter_async_context(open_storage(config.database))

    # bridge 创建完成后立即登记
    stack.push_async_callback(_close_resource, bridge.close)

    # Provider 创建完成后立即登记
    stack.callback(shutdown_sandbox_provider)

    if config.subagents.enabled:
        # 先登记幂等关闭，再进行可能部分成功的启动
        stack.push_async_callback(_close_resource, subagents.stop)
        await subagents.start()

    # manager 构建完成后立即登记
    stack.push_async_callback(_close_resource, manager.aclose)
    yield
```

上例省略具体实例创建和 app.state 赋值，完整代码以 app.py 为准。

到 yield 表示初始化完成，FastAPI 可以提供服务。正常停止、服务运行范围抛异常，或后面的初始化步骤失败，都会触发栈退出。只清理已经登记的资源，不要求所有资源都成功创建。

例如：子运行时已启动，Agent 构建失败。没有 RunManager 可关闭，但栈会停止子运行时，随后释放 Provider、事件桥和存储，不把后台线程遗留到进程退出。

## 四、三个 API 必须分清

### enter_async_context

```python
storage = await stack.enter_async_context(open_storage(...))
```

相当于进入异步上下文并把 __aexit__ 登记到栈里。返回的是 __aenter__ 的结果，因此可直接使用 storage。

如果 __aenter__ 本身失败，该上下文的 __aexit__ 不会自动被登记调用。open_storage 必须自行负责其内部部分初始化资源；它已经有自己的退出栈和排空处理。外层栈只管理成功进入后的生命周期。

### push_async_callback

```python
stack.push_async_callback(_close_resource, manager.aclose)
```

登记一个异步清理回调，退出时才调用并 await。登记动作本身不需要 await，也不会立即关闭资源。

传入的是绑定方法 manager.aclose，不是 manager.aclose()。前者只是一个可调用对象；后者会提前生成协程，容易在启动失败时留下未等待的协程对象。

这个 API 的回调不接收异常三元组，也不能靠返回 True 抑制异常。需要完整上下文协议时使用 enter_async_context 或更低层的 push_async_exit，不能混用语义。

### callback

```python
stack.callback(shutdown_sandbox_provider)
```

登记同步清理回调。当前 Provider 关闭是同步接口，因此不能把它当异步函数 await。未来如果 Provider 关闭有异步协议，应相应更换接入方式，而不是在回调里偷偷阻塞长时间网络请求。

## 五、为什么保留 _close_resource 和 drain_close

```python
async def _close_resource(close):
    await drain_close(close())
```

_close_resource 是通用关闭适配器，close 是绑定方法。退出时才调用 close() 创建关闭协程，然后用 drain_close（已有 await_drained 的别名）保护排空。

取消场景：

```text
正在关闭 RunManager
    ↓
lifespan 收到取消
    ↓
shield 使关闭任务继续运行
    ↓
等待主 Run 与清理任务真正结束
    ↓
传播取消，AsyncExitStack 继续执行剩余退出操作
```

没有这层保护，退出栈虽然还会尝试其他回调，但 manager 的关闭可能已经被中断，随后数据库被关闭，留下正在访问连接的任务。

SubagentRuntime.stop 内部原本也有排空保护，仍然保留。组件可在退出栈之外独立调用，也必须正确处理取消；Gateway 的保护表达自身资源管理契约，不能替代组件的内部契约。

## 六、为什么 Subagent 的关闭在 start 前登记

先创建对象，再登记它的幂等 stop，然后 await start。这样部分启动失败也有明确的清理责任。当前 SubagentRuntime.start 自身也清理启动取消，stop 允许重复调用，双方可以配合。

这不是所有资源都能套用的规则：对象必须提供“尚未启动或部分启动也能安全关闭”的接口。没有这个契约时，应封装启动失败清理，不能盲目先登记一个不安全的 stop。

Provider 等同步获取对象，则在成功获取后立即登记。构造函数内部尚未返回时发生的部分失败，仍由组件自身负责。

## 七、退出异常与 finally 的关系

AsyncExitStack 内部仍基于异常处理与清理机制，并不是消除了 finally。如果一个回调报错，它会继续尝试剩余清理，再向外传播异常；不要把这解释成关闭错误被吞掉。

若多个回调都失败，或取消之后又发生关闭错误，最终异常会按 Python 的异常链规则处理，不承诺原异常永远是最外层。Teacher 目前不新增统一错误聚合策略。

生产 DeerFlow 在资源栈外仍保留必要 finally，先排空主 Run 再退出存储。是否保留 finally 取决于作用域和责任，不是“出现 finally 就设计不好”。本课将可表达的依赖顺序直接登记进栈，组件内部 finally 保持不变。

## 八、生产源码对照

- [backend/app/gateway/deps.py](../../../../backend/app/gateway/deps.py)：langgraph_runtime 中的 AsyncExitStack、enter_async_context、同步和异步回调登记；yield 后先排空 Run 再退出底层资源。
- [backend/app/gateway/app.py](../../../../backend/app/gateway/app.py)：lifespan 组织服务初始化与关闭。
- [Teacher persistence/provider.py](../../harness/mini_deerflow/persistence/provider.py)：本项目已有的存储内部退出栈与 drain_close。
- [Teacher cancellation.py](../../harness/mini_deerflow/runtime/cancellation.py)：重复取消下的等待排空。
- [Teacher SubagentRuntime](../../harness/mini_deerflow/subagents/runtime.py)：cancel、stop 与线程 join。

本课不复制生产的心跳、恢复流、扩展通知等尚未纳入项目的服务，也不改变主子任务的预算与事件协议。

## 九、验证与作业阅读顺序

[test_lifespan_exit_stack.py](../../tests/test_lifespan_exit_stack.py) 覆盖正常退出、关闭子功能、部分 start 失败、Agent 构建失败、关闭回调报错、重复取消时的退出顺序。

还使用真实 SubagentRuntime 验证 Agent 构建失败后线程退出，并以真实 RunManager 和后台子执行验证退出时活动任务都完成取消清理。业务模型部分使用替身，不调用在线模型。

作业建议先画出依赖顺序，再重构 lifespan。优先保证已经登记的资源在所有路径上释放，不要先为所有类增加 __aenter__/__aexit__，那不是使用 AsyncExitStack 的必要条件。

面试自测：为什么登记顺序不是关闭顺序？为什么 stack 本身不能解决重复取消？为什么 __aenter__ 失败需要组件自清理？为什么传 manager.aclose 而不是 manager.aclose()？为什么生产仍保留 finally？
