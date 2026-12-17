# 阶段 05：SSE、事件桥与取消——设计、重点与面试

本文作业源码路径相对 `examples/mini-deerflow-backend`，以当前实际接口解释早期设计。历史讲义中的 RunSnapshot.output、单 messages 流等已经演进，不应直接复制为当前代码。

## 一、模块如何设计

### 1. 从两个需求出发

第四阶段能创建和查询 Run，但用户等待时看不到过程；还需要能够主动停止执行。因此这一阶段增加事件流和取消两个方向的通道。

设计时要先区分“执行任务”和“观看任务”：客户端断线后，后台 Run 不应因为失去这个消费者就自动重新执行；另一个客户端连接也不应启动第二个 Agent。

### 2. 为什么增加 StreamBridge

```text
Agent.astream → RunManager → StreamBridge → SSE 路由 → 客户端
                         ↑
                每个订阅者独立游标
```

RunManager 是生产者，只发布统一事件；路由是消费者，只订阅并编码 SSE；Bridge 管理事件日志、游标、等待和结束。
这使生产与消费可以不同步，也让晚到连接、多个观看者和有限历史重放成为可能。

### 3. 为什么不能所有客户端共用一个消费队列

一个队列的 get 会拿走元素，可能变成多个客户端瓜分事件。当前实现维护每个 Run 的共享有界日志，每个订阅者拥有自己的读取偏移，不会取走其他人的数据。
源码个别注释仍使用“队列”的通俗说法，复习时应以真实数据结构理解：events 列表、start_offset 和每个订阅的游标。

## 二、完整调用与关闭流程

```text
创建 Run → 后台 astream 持续产生输出
  → RunManager 标准化消息并 publish
  → Bridge 追加事件，通知等待中的订阅者
  → 订阅者读取自己的下一条事件
  → 路由编码 id/event/data，并交给 StreamingResponse
  → 客户端展示增量

执行结束 → 发布终态 → 标记事件流结束
  → 已有事件读完 → END_SENTINEL → 路由发送 end 并结束响应
```

当前既可创建 Run 后按 ID 订阅，也有创建并流式返回的路由。是否发生一次新的执行，取决于路由是否调用 create_run，而不是它是否返回 SSE。

## 三、实现重点：消息流与 SSE 协议

### astream 输出不是纯文本

早期单模式 messages 输出是 `(message_chunk, metadata)`；当前 RunManager 请求 `stream_mode=["messages", "values"]`，外层输出为 `(mode, chunk)`。
messages 分支再解包消息与元数据，values 分支读取最终状态等信息。测试替身也必须模拟实际模式结构，否则会发生解包错误。

消息转换器保留文本块、reasoning 和工具调用增量等结构，不应把所有块强制拼成一个普通字符串。
调试台应区分消息事件与最终状态事件，不能因为页面没有展示字段就判断服务端没有发送。

### SSE 帧怎样编码

```text
id: 1760000000000-2
event: message
data: {"content":"你好"}

```

空行结束一帧，data 中 JSON 先序列化；响应类型为 text/event-stream。
heartbeat 使用 SSE 注释帧，不是助手回答。status 描述执行状态，end 描述流结束，两者不能互相代替。
内层 END_SENTINEL、HEARTBEAT_SENTINEL 是程序控制消息，由 HTTP 层转换，不直接把内部对象作为业务文本输出。

### HTTP 断开与取消是两件事

订阅协程结束只是一个消费者离开，不应直接取消 RunManager 中的任务。取消执行使用独立的取消接口。
POST SSE 请求若携带请求体，浏览器通常需要 fetch 等方式读取；不能假设原生 EventSource 能直接发送 POST 和 JSON 请求体。

## 四、实现重点：有限重放与多订阅者

### 为什么事件有 ID 和绝对偏移

Last-Event-ID 表示客户端最后成功收到的事件，恢复应从下一条开始。
日志裁剪后，列表下标 0 已不代表最初事件，所以使用 start_offset 区分“完整序列中的位置”与“当前列表中的下标”。

例如裁掉前 100 条后，绝对偏移 103 对应当前列表下标 3。若直接把绝对序号作为列表下标，就会跳过数据或读错位置。

### 为什么要返回 StreamGap

客户端需要的历史可能已被裁剪或清理。此时不能静默从现有最早事件继续，伪装成完整重放；Bridge 返回 StreamGap 告知数据不连续。
客户端应重新获取可用状态并重建展示。本阶段没有完整持久化事件存储，不能承诺总能恢复所有历史增量。

### Condition 与心跳

没有新事件时使用 asyncio.Condition 等待，publish 后通知读者；读者醒来应重新检查条件，因为唤醒不代表一定有自己需要的数据。
等待超过心跳间隔则发 heartbeat。它维持连接并表明通道仍活着，不意味着模型正在持续产生 Token。
锁内只处理日志状态，不跨网络发送数据，避免慢客户端拖住生产者。

### 有界日志与清理

限制保留事件数是内存控制，也意味着慢客户端可能遇到 gap，而不是保证无限可靠投递。
结束后的流会按保留策略回收。清理应唤醒旧订阅者，让它们结束或得到 gap，不能让它们永远等待，也不能悄悄切换到同 ID 后来新建的另一代日志。

## 五、取消怎样设计

```text
取消 HTTP 请求 → Manager 查找 Task → task.cancel()
  → 执行协程在取消点收到 CancelledError
  → 更新 cancelled，发布状态，执行 finally 收尾
  → 结束流并安排清理
```

取消是协作式异常传播，不是强杀线程、撤销已写文件或保证远端请求立即停止。后续 Sandbox 阶段为子进程和环境获取分别补充具体清理契约。
排队尚未开始的任务也需要进入终态；不能只依赖执行函数内部的 except，因为它可能还没有开始运行。
正常完成的任务不应被重复取消后改写成 cancelled。服务关闭要取消并等待仍在运行的任务及清理任务。

GraphBubbleUp 等图控制信号与普通工具异常也需要区分；这一点在后续工具错误中间件中进一步落实。

## 六、源码导航与生产对照

- `harness/mini_deerflow/streaming/base.py`：StreamEvent、StreamGap、哨兵和 Bridge 契约。
- `harness/mini_deerflow/streaming/memory.py`：共享事件日志、游标、Condition、心跳与回收。
- `harness/mini_deerflow/runtime/runs.py`：生产事件、取消、终态与流清理。
- `harness/mini_deerflow/runtime/message_stream.py`：消息结构标准化。
- `app/routers/runs.py`：SSE 编码、订阅和取消 HTTP 入口。
- `scripts/request_stream.py`：客户端流请求示例。
- [原教学讲义](../../../mini-deerflow-teacher/docs/teaching/stage-05-sse-cancellation.md)：历史讲义，部分输出格式已演进。
- DeerFlow 对照：`backend/packages/harness/deerflow/runtime/` 的运行与事件桥接、`backend/app/gateway/` 的流路由；生产还支持跨进程与持久化相关能力。

## 七、面试表达与追问

**怎样概括设计？** 我把后台执行与 HTTP 消费分离，用按 Run 的有界事件日志连接，消费者独立游标读取，提供续传、gap、心跳和独立取消。

**为什么不用 WebSocket？** 当前主要是服务端推送增量，取消可通过单独 HTTP 接口完成，SSE 已能满足需求。需要持续双向交互时再评估其他协议。

**SSE 自动保证不断线和不丢消息吗？** 不保证。恢复需要事件 ID、日志保留和客户端策略；内存裁剪与进程退出都可能使历史不可恢复。

**为什么收到 completed 还要 end？** completed 是业务终态，end 是传输结束协议；区分后才能解释失败、取消及读完历史后的连接收尾。

**慢客户端会怎样？** 不阻止其他游标读取，但如果落后超过保留窗口会收到 gap。当前没有无限缓冲或保证全量投递。

**task.cancel 是否保证工具副作用撤销？** 不保证。具体资源需要自己的清理策略，已发生的外部副作用也可能无法回滚。

验证边界：可以用假模型流和多个订阅者验证协议及游标；真实模型、代理缓冲、浏览器显示、断线网络和多进程恢复仍需要相应的实际联调。
