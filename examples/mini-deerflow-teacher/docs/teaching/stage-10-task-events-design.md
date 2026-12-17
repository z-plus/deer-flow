# 第十阶段第四课：Subagent 进度事件与结果展示设计

第三课的用量归因已验收并提交。Teacher 已接通普通 task 的后端进度与持久化链路，具体源码、协议和边界见 [实现讲义](stage-10-task-events.md)。作业前端尚未接入任务卡片；下文保留模块设计与生产阅读入口。

## 一、为什么需要事件

主 Agent 等待子执行时，用户可能只看到一个尚未完成的 task 工具。结果返回前，不知道子任务是否启动、正在处理什么、是否失败或超时。

事件让执行过程可观察，不改变模型任务本身。后端状态是真实执行事实，事件负责传递，前端负责展示；不能为了让卡片显示“完成”而修改执行状态。

## 二、职责分工

| 层 | 职责 |
| --- | --- |
| Executor / 子结果 | 收集子步骤、累计用量及终态事实 |
| task 工具 | 在父 Run 范围发布开始、步骤和结束事件，关联原 tool_call_id |
| Gateway / StreamBridge | 将事件送给 SSE，并沿既有持久化链路保存 |
| 前端任务状态层 | 按任务标识合并进度，去重、恢复、保护终态 |
| 任务卡片 | 展示说明、状态、步骤、最终结果和用量 |

不要让模型输出文本承担状态协议，也不要把子模型所有流量直接拼接到主回答中。

## 三、当前 DeerFlow 源码入口

1. [task_tool.py](../../../../backend/packages/harness/deerflow/tools/builtins/task_tool.py)：从 task_started 看起，再看轮询结果的 task_running、task_completed、task_failed、task_cancelled、task_timed_out 分支。
2. [subagents/executor.py](../../../../backend/packages/harness/deerflow/subagents/executor.py)：子执行的状态、消息、用量如何生成和保留。
3. [step_events.py](../../../../backend/packages/harness/deerflow/subagents/step_events.py)：用于流和持久化的紧凑步骤形状，显示截断不等于裁剪子模型上下文。
4. [runtime/runs/worker.py](../../../../backend/packages/harness/deerflow/runtime/runs/worker.py)：主运行如何处理和保存自定义事件。
5. [tasks/lifecycle.ts](../../../../frontend/src/core/tasks/lifecycle.ts)：前端将事件合并成任务状态。
6. [tasks/steps.ts](../../../../frontend/src/core/tasks/steps.ts)：子消息转换为展示步骤。
7. [tasks/types.ts](../../../../frontend/src/core/tasks/types.ts)：任务与步骤类型。
8. [threads/hooks.ts](../../../../frontend/src/core/threads/hooks.ts)：父对话流接收 task_running 等事件的实际入口。

Teacher 使用现有轻量 Gateway 和作业 Vue 调试台，不复制生产 Next.js 的全部组件；事件含义、身份关联、取消和恢复语义仍需对照生产。

## 四、一次执行的可观察链路

```text
父模型提出 task
    ↓
后端实际启动委派，发布 task_started
    ↓
子模型或工具产生新的可展示步骤
    ↓
task_running 携带步骤序号和累计用量快照
    ↓
子执行结束并完成必要清理
    ↓
发布对应 completed / failed / cancelled / timed_out 终态事件
    ↓
配对 ToolMessage 返回父图，父 Agent 继续汇总
```

后端最终结果与流中的终态应保持一致。父取消仍要传播取消，不可为了发布“完成卡片”而伪造成功结果。

## 五、重点边界

### 身份与去重

生产模型提供的 tool_call_id 用于工具消息和前端任务事件关联；服务端执行 UUID 用于后台执行所有权。前端关联范围还应包含父 Run，不能把不同 Run 中相同 tool_call_id 的任务混在一起。

SSE 重放不是新事件执行。步骤应有稳定序号，恢复时按事件或步骤 ID 去重，不能无限追加重复条目。终态到达后，较旧 running 事件不能覆盖它。

### 用量快照不是增量

生产 task_running 使用累计 usage 快照，前端应替换对应任务的累计值。若收到100、200、300，结果是300，不是600。

卡片用量是观察数据，不再计入父账本第二次。父预算仍由第三课的可信工具元数据与消息归因处理。

### 刷新恢复

只在内存中画卡片，刷新后就会丢失进度。任务事件应沿已有数据库事件存储保存并重放；重放内容与实时内容采用同一合并规则。

服务重启后有历史 running 卡片，不表示后台任务仍可恢复。没有实现跨进程续跑时，应按既有 Run 中断语义展示，不能把历史记录冒充活跃执行。

### 跨循环

子 Agent 在隔离循环运行，父 SSE 在 Gateway 循环发布。必须通过明确桥接或由父工具观察结果发布，不把父流写入器和数据库连接随意带进子循环。

实现前应选择与当前普通 task 执行器契约一致的方式，并说明与生产轮询/事件链路的对应关系；不能只让日志里出现状态就宣称前端链路完成。

## 六、后续实现验收范围

Teacher 先接后端开始、步骤和终态事件，以及 Gateway 转发与数据库恢复；随后按用户授权更新作业前端的任务卡片。不要在用户完成后端作业前自动覆盖作业实现。

至少验证：正常执行、失败、超时、父取消、并发任务不串线、重复事件不重复步骤、终态不倒退、刷新恢复，以及用量快照不重复相加。

不在本课增加持久批处理、跨进程任务接管、完整生产报告证据或模型请求抓取调试。此前已撤回的请求抓取功能保持撤回。
