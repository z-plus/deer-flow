# 第十阶段第四课复习：Subagent 进度事件

## 模块如何设计

把“执行任务”和“观察任务”分开。子执行器负责子图与资源生命周期，只把步骤和累计用量写入线程安全快照。父 task 工具观察快照，TaskProgress 将快照转换成事件；Run 级发布器接入 StreamBridge，前端把事件合并为卡片。观察事件不参与预算记账，不能用卡片显示状态反过来决定执行成功。

例如子任务计算 1+2：发布 started；子模型提出 add 调用；工具返回 3；子模型回答 3；资源清理完成后发布 completed。父工具第一次轮询时任务可能已经完成，仍应补齐全部步骤再发终态。

## 源码导航与调用流程

1. [step_events.py](../../harness/mini_deerflow/subagents/step_events.py)：从 AIMessage、ToolMessage 提取步骤预览，按消息身份去重，并处理摘要导致的前缀变化。
2. [executor.py](../../harness/mini_deerflow/subagents/executor.py)：子图 astream(values) 采集步骤，发布加锁快照。读取时复制后释放锁，不持锁做网络或数据库 I/O。
3. [task_tool.py](../../harness/mini_deerflow/subagents/task_tool.py)：提交子执行、发布 started、定时 flush；finally 取消并排空未完成子执行，保存用量收据，再发送剩余步骤和终态。
4. [events.py](../../harness/mini_deerflow/subagents/events.py)：TaskProgress 管理单次委派的 sequence、cursor、terminal；TaskEventPublisher 绑定父 Run 和 Gateway 循环。
5. [runs.py](../../harness/mini_deerflow/runtime/runs.py)：把发布器注入 context，Bridge 沿既有事件链路持久化和提供 SSE。
6. [App.vue](../../frontend/src/App.vue) → [subtasks.js](../../frontend/src/subtasks.js) → [SubagentCard.vue](../../frontend/src/SubagentCard.vue)：接收 custom，合并任务状态，渲染卡片。刷新后数据库事件仍进入同一个 consume。

## 为什么保留两种发布路径

Gateway：TaskProgress → TaskEventPublisher → StreamBridge → SSE。这里的 custom 是 SSE 事件名称，不经过 LangGraph custom 流。

独立图：TaskProgress → get_stream_writer() → LangGraph custom → 图消费者。没有 Gateway 发布器时才走此路径，两者不同时使用。

直接发布的主要原因是取消收尾：父 astream 消费者可能已因取消退出，而 task 的 finally 仍需排空子执行并发送 cancelled。直接发布不依赖父图继续消费 custom。它仍依赖事件服务可用，不保证进程崩溃时绝不丢失或全链路 exactly-once。

## 重点理解的边界

- task_id 对应父 tool_call_id；execution_id 标识实际子执行；前端主键还包含 run_id，防止跨 Run 串线。
- sequence 是本任务事件序号；message_index 是步骤序号；cursor 是已成功发布的步骤数。发布成功后才推进 cursor，因此失败重试可能重复，消费方必须去重。
- started 表示委派已接收，可能仍在等待并发容量；completed 在子执行清理后发送。
- 子循环只写快照。同步父工具通过 run_coroutine_threadsafe 把发布交回 Gateway 循环；不能在同一循环阻塞调用 result，否则死锁。
- asyncio.wait 的轮询超时不会取消任务；父取消必须取消真正的子执行并等待清理，不能只取消跨线程通知 Future。
- finally 的清理由 await_drained 保护。原始执行错误或取消优先，次要发布错误不能覆盖它；发布失败也不能被描述为发布成功。
- 步骤可能被截断，仅用于展示，不改变模型上下文。截断不是脱敏。

## Token 与前端恢复

running 的 usage 是累计快照：先收到 100，再收到 200，当前是 200，不是 300。多个补发步骤可能都携带同一个最新快照。

卡片用量只用于观察；父 TokenBudget 已通过可信工具元数据完成归因，前端会话统计只汇总主回答 tokenUsage，不能把卡片再加一次。

步骤按 message_index 去重，旧 running 不能覆盖终态；迟到的缺失步骤仍可补齐。父执行已结束而未收到子终态时标记中断，不伪造 completed。网络断线本身不等于任务终止。

## 面试问答

为什么不让子线程直接发事件？避免跨事件循环操作 Gateway 资源，并让子执行与发布通道解耦。

为什么完成前还要 flush？短任务可能在两次轮询之间完成，否则全部过程都会丢失。

数据库持久化是否意味着 exactly-once？不是，提交确认和传输重放仍可能产生重复，需要稳定身份与幂等合并。

进程重启能继续子任务吗？本课只能恢复历史展示，不能恢复原来的线程、事件循环与执行中协程。

## 验证范围

Teacher：141 通过、1 跳过；作业：53 通过、1 跳过；前端 8 项通过，Vite 构建通过。后端使用本地模型替身，未进行在线模型、浏览器端到端、PostgreSQL 或 RemoteSandbox 验收。
