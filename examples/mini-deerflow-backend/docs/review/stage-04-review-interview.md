# 阶段 04：Gateway 与异步 Run——设计、重点与面试

本文作业源码路径相对 `examples/mini-deerflow-backend`。第四阶段原本使用 ainvoke 执行；当前已由第五阶段改为 astream，后续又加入中间件和 Sandbox，阅读时应区分阶段增量。

## 一、模块如何设计

### 1. 为什么引入 Run

Agent 可能经历多次模型和工具调用。HTTP 创建请求若一直等待完整执行，客户端只能保持长连接，也不容易独立查询执行状态或发出取消。

因此把一次执行建模为 Run：创建请求先登记并返回 ID，执行由服务端持有的任务完成，客户端按 ID 查询。这是将请求的生命周期与工作的生命周期分开。

“异步 Run”指服务端后台任务，不代表每个函数都自动非阻塞，也不代表任务已持久化到外部队列。

### 2. 先建领域模型，再加 HTTP

| 组件 | 职责 | 不应承担什么 |
| --- | --- | --- |
| RunSnapshot / RunStatus | 描述一次执行及其状态 | 不直接读写 HTTP 响应 |
| AgentRuntime Protocol | 声明 Manager 需要的最小执行接口 | 不暴露图的内部节点 |
| RunManager | 登记、启动、查询、更新、取消和关闭任务 | 不负责 FastAPI 参数解析 |
| router | 校验请求、调用 Manager、映射响应与错误 | 不操作 Manager 的私有字典 |
| lifespan | 创建共享依赖和关闭资源 | 不处理某个用户的模型回答 |

Harness 不导入 app，业务层可独立使用和验证。Gateway 把 HTTP 转成业务调用，这一边界也为未来其他入口复用运行能力提供条件。

### 3. thread_id 与 run_id

thread_id 关联一段对话，可以经历多次执行；run_id 标识其中一次执行。把 run_id 用作 checkpoint 的 thread_id，会让每次追问变成新的历史命名空间。

## 二、从启动到请求的完整流程

```text
create_app 注册模块级 router
  → lifespan 创建模型、checkpointer、Agent、RunManager
  → 服务保存到 app.state
  → POST 创建请求
  → get_run_manager(request) 取得共享服务
  → create_run 校验输入，登记 queued，创建 Task 并保存引用
  → 返回 HTTP 202 与 Run 快照
  → 后台任务变为 running，执行 Agent
  → 更新 completed 或 failed
  → GET 按 run_id 查询最新快照
```

202 表示服务接受了执行请求，不表示模型已经成功完成。是否完成要看后续状态。

## 三、实现重点

### Run 状态机

第四阶段主流程是 queued → running → completed/failed。第五阶段加入 cancelled 终态。
需要覆盖排队时被取消、执行中失败以及关闭服务的情况，不能只实现成功路径。
当前 RunSnapshot 保存身份、状态、时间和错误等信息，不应把历史讲义中的 output 字段当作当前存在的 API。

### create_task 不是外部任务队列

`asyncio.create_task()` 让协程在当前事件循环中调度。Manager 必须持有 Task 引用，并在完成后清理任务注册。
Manager 的运行快照可继续保留供查询；清理 Task 对象不等于删除执行记录。
进程退出后内存任务和记录不会自动恢复，不能把它描述为可靠的分布式后台作业系统。

### 锁保护登记与修改

创建、取消、查询可能交错执行。asyncio.Lock 将关键状态操作串行化，避免关闭检查、登记快照和保存任务互相穿插。
锁保护 Manager 内部结构，不应长时间持锁等待模型，否则不同 Run 都会被外部延迟阻塞。
asyncio.Lock 不是跨进程锁，也不负责文件工具的线程安全。

### 快照应避免外部修改内部状态

返回 RunSnapshot 的副本，防止调用者直接改变 Manager 存储的对象。当前字段以标量为主，dataclasses.replace 足以复制这层结构；将来加入嵌套可变字段时需要重新检查复制边界。

### 关闭不是直接丢弃任务

aclose 停止接受新任务，取消仍在执行的任务，并等待清理完成。后续 Sandbox 阶段进一步要求先排空 Run，再关闭 Provider。
不等待任务就退出，可能留下未更新的状态或没有执行完的资源清理。

### 路由只做协议适配

空请求等参数问题由 Pydantic 或业务校验处理；不存在的 Run 映射为 404，业务输入错误可映射为 422。
模块级 router 在处理请求时从 request.app.state 获取服务，不需要创建路由工厂闭包持有另一份 Manager。

## 四、源码导航与当前演进

- `harness/mini_deerflow/runtime/runs.py`：Protocol、状态、快照、RunManager 和后台执行。
- `app/routers/runs.py`：创建、查询、订阅和取消 HTTP 接口。
- `app/gateway/deps.py`：按请求获取共享 RunManager。
- `app/gateway/app.py`：lifespan 与应用组装。
- `app/cli.py`：启动入口；不负责每个请求的业务。
- `harness/mini_deerflow/runtime/agent_runtime.py`：第七阶段增加的配置运行适配器，不能算作第四阶段最初交付。
- [原教学讲义](../../../mini-deerflow-teacher/docs/teaching/stage-04-fastapi-async-runs.md)：原讲义。
- DeerFlow 对照：`backend/packages/harness/deerflow/runtime/`、`backend/app/gateway/`，沿用业务运行层与 Gateway 适配层分离的思想。

## 五、面试表达与追问

**为什么不让路由直接 await 模型？** 需要可查询、可取消的后台执行生命周期。即使使用异步 HTTP 函数，也不等于请求已与执行解耦。

**后台执行必须用 FastAPI BackgroundTasks 吗？** 不必。这里由 RunManager 持有 asyncio.Task，以便主动查询、取消和统一关闭；重点是生命周期归属清楚。

**为什么 Manager 用 Protocol 依赖 Agent？** 它只需要调用公开运行接口，不应知道内部图节点或具体服务商。假实现也能验证运行管理逻辑。

**HTTP 返回成功是否代表工具成功？** 创建返回 202 只是接受请求。工具可能返回错误，Run 也可能失败，需要区分协议成功与业务执行结果。

**服务重启后可以继续运行吗？** 当前不保证。持久化 Run、事件、任务恢复和重放策略属于后续阶段。

复习时能解释每个对象由谁创建、由谁关闭，以及请求结束后为什么任务仍有明确的持有者。
