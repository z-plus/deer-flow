# 第十阶段第四课：Subagent 进度事件执行链路

## 一、设计与职责

本课给普通 task 加上可观察过程。子执行器采集步骤和累计消费，父工具观察线程安全快照并发布事件；Gateway 把事件放入原有 StreamBridge。数据库模式沿既有事件存储保存，因此刷新和重连能重放。

事件是执行事实的投影，不参与模型推理或父预算累计。父消息、子消息仍隔离，第三课的用量归因继续负责父预算，不能再把进度事件的数字加到账本。

| 文件 | 职责 |
| --- | --- |
| subagents/step_events.py | 把 AI 请求、工具结果转换成紧凑消息，去重和处理摘要后的前缀变化 |
| subagents/executor.py | values 流采集所有新增步骤，提供加锁快照 |
| subagents/events.py | Run 级发布入口和 TaskProgress，组织开始、步骤、终态 |
| subagents/task_tool.py | 父工具观察进度，正常和异常退出都排空并发送最终事件 |
| runtime/runs.py | 绑定父 Run 发布入口，提供 custom 事件转发与存储 |

## 二、从哪里看

先读 [step_events.py](../../harness/mini_deerflow/subagents/step_events.py)，再看 [executor.py](../../harness/mini_deerflow/subagents/executor.py) 的 astream 与 capture_progress。接着看 [events.py](../../harness/mini_deerflow/subagents/events.py) 的 TaskProgress，最后看 [task_tool.py](../../harness/mini_deerflow/subagents/task_tool.py) 和 [runs.py](../../harness/mini_deerflow/runtime/runs.py)。

生产入口和前端状态参考仍见 [设计课](stage-10-task-events-design.md)。本项目没有复制生产的完整事件目录与 Next.js 任务卡片；本课完成后端、持久化与轻量 Vue 卡片闭环。

## 三、具体调用流程

```text
RunManager 创建本次 Run 的 TaskEventPublisher
    ↓
父图调用 task，子执行被运行时接收
    ↓
父工具发布 task_started，状态 pending 表示已接受委派
    ↓
子图 astream(values) 输出状态
    ↓
采集全部新增 AIMessage / ToolMessage，保存紧凑步骤与累计用量
    ↓
父工具按间隔读取快照，每个新步骤发布一次 task_running
    ↓
子执行完成清理并确定终态
    ↓
父工具补发尚未发布的步骤，再发布一个终态事件
    ↓
配对 ToolMessage 返回父图，主 Agent 继续汇总
```

task_started 不承诺子任务已获得执行容量；它可能仍在排队。第一条实际步骤才产生 task_running。

## 四、事件协议

SSE 的事件名是 custom，data.type 标识 task 事件：

```text
event: custom
data: {"type":"task_running", ...}
```

所有生命周期事件带 task_id（模型 tool_call_id）、execution_id（服务端 UUID）、description、subagent_type、model_name、sequence。Gateway 还绑定 run_id，不能由模型参数指定它。

| data.type | 重要字段 |
| --- | --- |
| task_started | status=pending，委派说明 |
| task_running | message_index、total_messages、紧凑 message、累计 usage |
| task_completed | status、result、stop_reason、usage、步骤总数 |
| task_failed | error、已报告 usage 与停止原因 |
| task_cancelled | 已清理后的 cancelled 状态及 usage |
| task_timed_out | 已清理后的 timed_out 状态及 usage |

message 包含 type、content、可选 id，以及 AI 的 tool_calls 或工具结果的 name/tool_call_id/status。文本与参数可显示截断，truncated/args_truncated 表明预览不完整；真实消息不被修改。

步骤消息比生产原始 model_dump 更精简，不包含二进制媒体和任意 artifact。前端按本课明确的消息字段实现，不能假设已移植生产所有 step/report 字段。

## 五、采集为什么不能只取末条消息

values 帧可重复输出完整历史，一个工具节点也可能同时新增多个 ToolMessage。只取末条会丢失其他并行工具结果。

StepCollector 记录消息前缀，正常增长时扫描新增后缀并复查末条；摘要收缩或前缀替换时重扫，用消息 ID 排除旧步骤。没有 ID 时用紧凑内容去重。

同一消息的预算/技能中间件副本不重复当成新步骤。AI 工具请求只表示提出操作，不等于操作成功；实际工具结果和终态才说明执行事实。

## 六、跨循环与两种发布入口

Gateway 运行中，父工具从 runtime.context 取得 TaskEventPublisher，在父循环调用 bridge.publish。同步工具在线程池运行时通过 run_coroutine_threadsafe 交回父循环，不能直接在线程里操作事件桥。

子循环不拿父 publisher，也不操作 SSE writer。它只写 SubagentResult 的加锁进度；父工具读取时取得深拷贝，在锁外发布，不能持锁 await。

独立 Agent.stream/astream 没有 Gateway 时，TaskProgress 使用 get_stream_writer 输出 LangGraph custom 流。调用方订阅 custom 模式即可看到；没有图运行上下文的直接工具调用则没有流订阅者。

两个入口二选一：Gateway 已直接发布，就不再经 writer 重发。RunManager 也支持转发嵌入图自行产生的合法 custom 任务事件。

与生产的对应关系：生产父 task 观察后台结果并发 custom 事件，worker 进一步转发和保存。本项目在 Gateway 场景把同一 custom 协议交给 Run 级发布入口，保证父图取消、不再消费 astream 时，收尾终态仍能先落库；独立图继续使用原生 writer。这不等于引入跨子循环的全局事件总线。

## 七、取消、错误与终态顺序

异步父工具用 asyncio.wait 等待完成 Future 或观察间隔到期；间隔到期不会取消 Future。父取消或发布失败时，finally 显式取消仍活跃的子执行，等待其清理与完成通知。

清理通过 await_drained 保护，重复取消不能让父 Run 提前结束。子清理后保存第三课消费收据，再补发步骤与终态；原 CancelledError/GraphBubbleUp 不会被伪装成成功 ToolMessage。

终态发布成功后 TaskProgress 不再重复发布。若事件存储失败，正常路径向外报错；若已有取消或执行异常，记录发布失败并保留原异常。不宣称存储故障时事件一定成功，或事件与 Run 状态跨表事务原子提交。

## 八、累计快照、稳定身份与重放

usage 是当前采集快照。例如100、200、300表示逐步替换为300，不是相加成600。一次轮询补发多个步骤时可共享同一个最新累计快照，它不是每个步骤独立消耗。

前端任务主键至少包含父 run_id 和 task_id，execution_id 用于辨别实际执行。步骤使用 execution_id + message_index 去重；sequence 描述本执行的事件顺序，不能跨任务直接比较。

数据库模式通过 DatabaseStreamBridge 保存原 custom 事件，不新增专用任务表。刷新从 ConversationStore.history 读回，Last-Event-ID 仍为 db-N；重连从游标之后继续。

传输或提交确认窗口可能带来重放，不能宣称全链路 exactly-once。前端按稳定步骤标识去重，终态不能被旧 running 覆盖。后台重启也不能把历史 running 误认为可续跑。

## 九、统一配置

```yaml
subagents:
  event_poll_interval: 0.1
  step_max_chars: 8192
```

event_poll_interval 是父工具观察间隔，不是子模型调用间隔。step_max_chars 限制单步骤文本和单个工具参数的显示长度，不是 Token 预算，也不影响模型上下文或文件产物。二者沿现有 subagents 启动快照，修改后重启。

## 十、验证范围与后续

[test_task_events.py](../../tests/test_task_events.py) 验证并行任务不串线、跨 Run 重复 tool_call_id、步骤多消息与摘要去重、显示截断、失败/超时/父取消终态、开始发布失败后无任务泄漏、独立同步异步 custom 流，以及 SQLite 重开后的历史和游标重放。

已有普通委派、预算和生命周期检查继续运行。所有模型使用本地替身，不调用在线模型，不宣称 PostgreSQL 或 RemoteSandbox 已实测。

本课后端与前端均已同步到当前作业；任务卡片、前端状态合并及刷新展示已接通。已撤回的模型请求抓取调试不属于本课，保持撤回。


## 前端调用流程与重点

1. App.vue 的 consume 接收 custom 事件，rememberTask 将其交给 subtasks.js。数据库刷新重放也走同一个入口。
2. applyTaskEvent 用 run_id、task_id、execution_id 定位任务；步骤按 message_index 去重，sequence 防止旧事件回退状态。用量为累计快照，直接替换。
3. App.vue 持有同一任务对象并创建一个 subagent 消息块；SubagentCard.vue 展示状态、步骤、结果与用量。有对应卡片时隐藏通用 task 工具卡片，原始事件仍保留。
4. 父执行结束而子任务缺少终态时标记为中断。之后若收到真实终态，可修正该本地显示。普通网络断线不会标记中断。
5. 子卡片用量仅用于观察，主回答的 tokenUsage 已包含子任务归因，会话统计不再次累加卡片用量。

验证：前端 8 项行为检查通过，Vite 构建通过；未进行在线模型调用或浏览器端到端验收。
