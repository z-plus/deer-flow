# 第十阶段第二课复习：资源初始化、AsyncExitStack 与取消排空

## 一、模块设计

Gateway 的 lifespan 是资源生命周期入口：启动时创建共享服务，保存到 app.state；退出时先结束使用资源的任务，再释放底层资源。路由继续按请求取得共享服务，不自行创建数据库连接或运行时。

本课将职责分两层：lifespan 编排初始化顺序；各 _init_* 方法负责创建、保存依赖和登记退出。资源自己的 aclose/stop 负责实际取消、等待和清理。AsyncExitStack 负责组织调用，不替代这些内部行为。

## 二、为什么要分开初始化与编排

所有代码放在 lifespan 中，容易混淆依赖、业务组装和关闭登记；拆分后可以先看全局顺序，再进入某个方法。

当前入口：[app/gateway/app.py](../../app/gateway/app.py)。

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

这些方法共用同一个 stack。不能在每个初始化方法中另建局部退出栈并立即退出，否则方法返回时资源就已经关闭。

| 方法 | 主要职责 |
| --- | --- |
| _init_storage | 进入存储上下文，保存 checkpoint、RunStore、ConversationStore |
| _init_stream_bridge | 选择数据库/内存事件桥，登记异步 close |
| _init_sandbox | 获取 Provider，登记同步关闭 |
| _init_agent_dependencies | 初始化模型、凭据、技能目录及基础工具 |
| _init_subagents | 按开关创建子运行时，登记 stop，再启动并添加 task |
| _init_agent_runtime | 创建初始主 Agent 和配置快照包装器 |
| _init_run_manager | 创建任务管理器，最后登记 aclose |

tools 从基础工具清单开始，_init_subagents 返回主图工具清单副本，子图仍得到基础工具。保留作业原有 add、multiply、division，而不只照搬 Teacher 的 add。

## 三、登记顺序和退出顺序

```text
登记：存储 → 事件桥 → Provider → 子运行时 → RunManager

退出：RunManager → 子运行时 → Provider → 事件桥 → 存储
```

后登记先退出。理由不是代码风格，而是资源依赖：

- 主 Run 收尾仍需要子执行、Sandbox、事件发布与数据库。
- 子执行必须先释放自己的租约，再关闭 Provider。
- 数据库事件桥关闭时，数据库仍须存在。
- checkpoint 连接不能在主图写入尚未结束时关闭。

## 四、三个登记 API

```python
storage = await stack.enter_async_context(open_storage(...))
stack.push_async_callback(_close_resource, bridge.close)
stack.callback(shutdown_sandbox_provider)
```

| API | 用法 |
| --- | --- |
| enter_async_context | 进入异步上下文并登记退出，返回进入结果 |
| push_async_callback | 登记退出时才调用并 await 的异步回调 |
| callback | 登记同步回调 |

登记回调不会立即关闭资源；push_async_callback 本身不需要 await。其回调不能通过返回 True 抑制异常，与完整 __aexit__ 协议不同。

如果进入上下文本身失败，对应 __aexit__ 不会自动运行。因此组件内部的部分启动清理仍必要；外层退出栈只能管理已经成功进入或已经明确登记的责任。

## 五、重点语句：传方法与调用方法

登记时传方法：

```python
stack.push_async_callback(_close_resource, manager.aclose)
```

退出适配器中才调用方法：

```python
async def _close_resource(close):
    await drain_close(close())
```

manager.aclose 是绑定方法，manager.aclose() 才产生可 await 的协程。曾经写成 drain_close(close)，会报 TypeError，关闭函数根本没有执行。

也不能在登记时提前生成一个无人等待的关闭协程。应传可调用方法，让退出过程创建并等待协程。

## 六、为什么退出栈之外还需要 drain_close

drain_close 是项目中 await_drained 的别名，源码见 [runtime/cancellation.py](../../harness/mini_deerflow/runtime/cancellation.py)。

当关闭过程被取消：

```text
manager.aclose 已开始
    ↓
外层收到取消
    ↓
shield 保持关闭任务运行，排空循环继续等待
    ↓
主任务和清理实际结束
    ↓
传播取消，退出栈继续处理其他资源
```

退出栈会尝试继续调用剩余回调，但不会自动确保某个已中断的关闭操作实际完成。没有排空，可能先中断 Manager 关闭，再释放仍被任务访问的数据库。

shield 不是强杀线程、回滚写文件或忽略所有取消。必须与保留任务引用、显式取消和等待完成一起理解。

## 七、部分启动失败和关闭错误

子运行时支持幂等 stop，因此先登记，再启动：

```python
stack.push_async_callback(_close_resource, app.state.subagent_runtime.stop)
await app.state.subagent_runtime.start()
```

start 一半失败，或者子线程已启动但随后 Agent 构建失败，栈会执行 stop，随后释放下层资源。不是任意对象都可这样做；前提是关闭方法允许尚未启动、部分启动和重复调用。

某个关闭回调报错时，退出栈仍会尝试其他回调，最后传播异常。它不会吞掉错误；多个失败的最终表现遵循异常链语义，不保证最初异常永远处于最外层。

## 八、本次重构中修复的回归

1. _close_resource 必须调用 close()，不能把方法当 awaitable。
2. 主模型和子模型都保留 app_config=credentials，凭据从原来的环境变量接口传入。当前分别创建等值快照，子工厂捕获自己的凭据字典。
3. 基础工具保留 multiply、division，结构重构不能意外删掉已有能力。

模块顶层旧有 dotenv 逻辑并非本课新增；本课没有顺带改造模型配置、鉴权或统一凭据生命周期。不要把“资源登记重构”描述为所有依赖已经热更新。

## 九、与 DeerFlow 对照

先读 [生产 gateway/deps.py](../../../../backend/app/gateway/deps.py) 的 langgraph_runtime：AsyncExitStack、enter_async_context、push_async_callback、callback，以及 yield 后排空 Run 的 finally。

生产仍有 finally，因为退出栈只是表达清理责任的一种方式。Teacher 把当前可表达的关闭顺序直接登记进栈；各组件的 finally 和取消清理仍保留，并未移除。

本课范围没有引入生产的心跳、扩展通知、恢复流等额外服务，也没有修改子 Agent 的业务执行或 Token 汇总。

## 十、验证与面试自测

代码检查确认职责拆分、依赖顺序、模型凭据和基础工具；现有作业测试 44 项通过、1 项跳过。另用作业实现运行了 8 项生命周期定向检查：正常关闭、子功能关闭、部分启动失败、Agent 构建失败、关闭报错、重复取消、真实子线程退出及活动主子任务排空。

这些是本地运行与替身驱动检查，不代表在线模型、PostgreSQL 或远程沙箱实测；没有通过测试数量推断未纳入的生产能力。

面试可按以下顺序说明：先画依赖图，再说明后进先出登记；解释 app.state 只保存共享依赖，初始化方法封装获取和退出责任；最后补充异常路径与取消排空。

自测：为什么不能直接 await close？为什么所有方法要共用栈？为什么异步上下文进入失败仍需自清理？为什么父任务必须先于数据库退出？为什么不能用 AsyncExitStack 代替组件内部 finally？
