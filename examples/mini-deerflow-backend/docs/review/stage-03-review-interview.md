# 阶段 03：Thread 与 Checkpoint——设计、重点与面试

本文作业源码路径相对 `examples/mini-deerflow-backend`。本阶段使用内存 checkpointer，不能将进程内会话恢复描述为数据库持久化。

## 一、模块如何设计

### 1. 从跨次调用的需求出发

第一次说“我喜欢红色”，第二次问“我喜欢什么颜色”，需要的是同一会话的状态恢复，而不是给每次请求创建一个全新的 Agent 历史。

设计上把执行图与历史存储分开：Agent 负责运行，checkpointer 负责保存和恢复，thread_id 决定使用哪一组历史。

### 2. 三个概念各有职责

| 概念 | 含义 | 不能混同为什么 |
| --- | --- | --- |
| State | 图此刻可见的数据 | 不是永久数据库记录的保证 |
| Checkpoint | 执行过程中保存的状态快照 | 不只是最终回答字符串 |
| Thread | 一组会话执行和 checkpoint 的归属标识 | 不是一次 Run，也不是用户认证凭证 |

通过工厂注入 checkpointer，让同一个 Agent 组装逻辑可以配合不同存储实现。当前 Gateway 创建 InMemorySaver 并在生命周期内复用。

## 二、完整调用流程

```text
服务启动创建 checkpointer，并交给 create_agent
  → 请求带 configurable.thread_id
  → 框架读取该 thread 的已有状态
  → 合并本次新增 HumanMessage
  → 模型/工具继续执行，保存后续 checkpoint
  → 下一次使用相同 thread_id 时继续恢复
```

相同 thread_id 只有在使用同一可访问存储及正确命名空间的前提下才能续聊。每次创建一个新的内存 saver，即便字符串相同，也没有上一次的数据。

调用示意：

```python
config = {"configurable": {"thread_id": "thread-a"}}
# agent 是已注入 checkpointer 的图；当前完整应用另需传入正确 context。
result = agent.invoke({"messages": [HumanMessage(content="我喜欢红色")]}, config=config, context={"user_id": "u", "thread_id": "thread-a"})
```

## 三、实现重点

### 每次只提交本次新增消息

历史由 checkpointer 恢复。如果客户端每次提交整段历史，服务端又从 checkpoint 恢复后合并，可能造成重复或意外覆盖；具体结果还受消息 ID 和 reducer 影响。
API 应明确谁维护历史，不能让客户端和服务端各维护一套互相叠加的事实来源。

### checkpoint 不只用于聊天记忆

保存的是图状态，消息只是其中一部分。后续摘要和目录信息也会随 State 保存。
读取 get_state(config) 可以查看最新快照，但 StateSnapshot 不是 AIMessage，消息通常在其 values 中。
保存 checkpoint 不等于当前应用已经实现故障恢复后的 Run 重放，这还需要任务与事件持久化设计。

### 生命周期决定内存数据是否还在

共享 saver 放在 Gateway lifespan 中初始化，路由复用同一运行组件。
内存存储在重启后丢失，也不能天然跨多 worker 共享。多实例需要共同可访问的持久存储及对应并发、归属和恢复策略。

### thread 隔离不是用户认证

不同 thread_id 通常隔离状态，但调用者若能任意指定别人的 ID，仅靠这个键不能证明权限。
当前教学 API 使用 user_id 与 thread_id 作为执行信息，没有因此自动获得完整多租户认证。
后续按用户隔离文件目录也不能反向证明消息 checkpoint 已建立同等的用户访问控制。

### 同一 thread 并发是独立问题

共享一个 saver 不代表自动解决同一对话的两次并发写入。生产需要明确串行化、冲突或分支策略；本阶段不宣称具备完整会话并发调度。

## 四、源码导航与生产对照

- `app/gateway/app.py`：创建 InMemorySaver，注入 Agent 并由服务生命周期共享。
- `harness/mini_deerflow/agents/lead_agent/agent.py`：将 checkpointer 交给 create_agent。
- `harness/mini_deerflow/runtime/runs.py`：构造 configurable.thread_id，并传入业务 context。
- `harness/mini_deerflow/checkpoints/`：课程模块目录；不要假设旧讲义中的辅助函数仍由当前包导出。
- [原教学讲义](../../../mini-deerflow-teacher/docs/teaching/stage-03-thread-checkpoints.md)：原讲义。
- DeerFlow 对照：`backend/packages/harness/deerflow/runtime/` 与 `config/checkpointer_config.py`，生产支持更多存储、缓存及恢复边界。

## 五、面试表达与追问

**怎样概括方案？** 把会话历史交给 checkpointer，通过 thread_id 关联多次调用，服务启动只创建一次共享存储，每次输入只提交新增消息。

**换一个 Agent 对象还能恢复吗？** 关键不是 Python 图对象是否相同，而是存储、状态结构、thread 和命名空间是否匹配。

**为什么不直接存聊天字符串？** 图还需要工具调用结构、消息 ID 和其他状态，纯文本丢失恢复执行所需的结构化信息。

**Checkpoint 等于长期记忆吗？** 不等于。它保存特定会话执行状态，跨会话提炼偏好和知识的长期记忆是另一套机制。

**数据库存储是否保证并发安全与权限？** 不自动保证。访问控制、同 thread 并发策略、任务恢复等仍需要明确设计。
