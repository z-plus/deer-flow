# 第十阶段第一课：Subagent 的模块设计与委派链路

第九阶段第二课已提交。本课进入 Subagent，先对照当前 DeerFlow 说明模块设计、调用流程与边界。Teacher 现已接通普通委派参考实现，具体文件、调用流程、配置和生产差异见 [执行闭环讲义](stage-10-subagents-execution.md)。下文先介绍生产设计，再对照实现阅读。

## 一、模块为什么存在

Lead Agent 面向用户协调任务，Subagent 接收一个边界明确的子任务，在独立的消息上下文中执行，并把结果交回主 Agent。

例如用户要求“分析项目的配置加载和数据库事务设计”。如果两个分析范围独立，可以分别委派，再由主 Agent核对并汇总。若第二步依赖第一步的产物，就不应为了并行把它们拆开；也不能让两个子任务同时修改同一批文件。

Skill 是供 Agent 阅读的工作流程；Subagent 是一次实际模型与工具执行。子 Agent 可以使用 Skill，但读取 Skill 不会自动创建子 Agent。

Subagent 与 asyncio.Task 也不同：前者是业务执行单元，后者是 Python 管理协程执行的对象。RunManager 管理用户 Run，子执行器管理这个 Run 内部的委派任务，两者不能混为同一份状态记录。

## 二、职责如何划分

| 模块 | 负责什么 |
| --- | --- |
| task 工具 | 接收任务描述、选择子 Agent 类型，取得父运行身份与资源，调用执行器并回传结果 |
| SubagentConfig / registry | 定义和查找角色说明、工具范围、模型、超时等配置 |
| SubagentExecutor | 创建子 Agent、执行模型与工具循环、收集结果和用量、处理结束状态 |
| SubagentResult | 保存一次子执行的身份、状态、结果、错误和停止原因 |
| SubagentRuntime | 协调相关服务的启动与停止；生产还管理更复杂的执行和批处理生命周期 |
| 限制中间件与容量管理 | 分别控制主模型的委派数量与实际执行容量，不能把两者混为一个计数器 |

Agent 内部继续使用 LangChain create_agent 及中间件，不用手写 StateGraph 替代。执行器是管理 Agent 生命周期的外层，不是另写一套模型工具循环。

## 三、生产的实际入口

建议按下列顺序阅读，链接指向当前仓库生产源码：

1. [task_tool.py](../../../../backend/packages/harness/deerflow/tools/builtins/task_tool.py)：task_tool 接口和委派输入，重点看 SubagentExecutor 的创建与结果回传。
2. [config.py](../../../../backend/packages/harness/deerflow/subagents/config.py)：SubagentConfig、模型继承和默认禁止继续调用 task 的设置。
3. [registry.py](../../../../backend/packages/harness/deerflow/subagents/registry.py)：内置、配置与受管理定义的查找与配置组合。
4. [executor.py](../../../../backend/packages/harness/deerflow/subagents/executor.py)：SubagentStatus、SubagentResult、execute_async、子图组装及终态处理。
5. [context_snapshot.py](../../../../backend/packages/harness/deerflow/subagents/context_snapshot.py)：委派上下文快照的选择和边界。
6. [subagent_limit_middleware.py](../../../../backend/packages/harness/deerflow/agents/middlewares/subagent_limit_middleware.py)：主模型提出 task 调用时的数量限制。
7. [runtime.py](../../../../backend/packages/harness/deerflow/subagents/runtime.py)：服务启动、停止及排空。
8. [turn_budget.py](../../../../backend/packages/harness/deerflow/subagents/turn_budget.py)：业务轮次数如何换算为图执行预算，不能直接把 recursion_limit 当模型调用次数。

当前生产实现还包含持久批处理、报告证据、知识来源、授权和跨执行边界资源处理。本阶段先理解普通 task 委派，不把这些生产能力都列为首课作业。

## 四、一次委派怎样执行

```text
用户请求进入主 Run
    ↓
Lead Agent 决定需要委派，提出 task 工具调用
    ↓
委派限制检查，task 工具校验类型与输入
    ↓
解析子 Agent 配置，准备父运行身份和必要上下文快照
    ↓
执行器创建新的子执行标识与结果对象
    ↓
获得执行容量，组装子 Agent 的模型、工具和中间件
    ↓
使用独立子消息状态运行子 Agent
    ↓
收集最终输出、错误、停止原因及模型用量
    ↓
task 工具向主图返回与原调用配对的结果
    ↓
Lead Agent 依据子结果继续工作或汇总回答用户
```

子任务结果必须回到原 task 工具调用上；不能插入不配对的消息破坏 AIMessage / ToolMessage 契约。子任务失败也需要让主 Agent 能判断和解释，不能无条件把它当成正常完成。

## 五、重点设计细节

### 1. 两种 ID 不能混用

生产 SubagentResult.task_id 是服务端生成的子执行标识；external_task_id 可以保存提供方 tool_call_id，用于关联父工具消息和事件。

不同父 Run 的模型可能产生相同 tool_call_id，因此不能用它作为全局子执行身份。服务端执行 ID 管理生命周期；外部 ID 负责消息关联。

### 2. 消息隔离不等于文件隔离

子 Agent 使用新的消息状态，不把父对话所有工具记录直接复制进去。父任务应传递明确的目标、必要事实和产物要求。

但子 Agent 可能在父任务的授权工作空间内工作。独立消息上下文不代表新建了 OS 隔离环境，也不代表写同一文件不会冲突。并行子任务需要不重叠的可变资源和输出路径。

### 3. 工具能力必须受控

子角色有自己的允许和禁止工具配置。默认禁止继续调用 task，避免递归委派无界增长。模型继承的是配置选择，不意味着把主 Agent 的所有状态、工具权限和 SDK 实例无条件照搬。

技能可发现范围和激活后的 allowed-tools 是不同层次。生产子 Agent 使用父运行用户身份获取可见技能，不能退回全局目录而扩大可见范围。Teacher 现阶段只有可信 public 技能，后续接入时仍应显式说明继承策略。

### 4. 状态、结果和停止原因分开

生产状态包含 pending、running、completed、failed、cancelled、timed_out。

状态描述执行结果；stop_reason 解释为什么提前结束，例如预算达到上限。达到预算但有可用部分产物，与完全没有输出，不应强行表现为同一种结果。主 Agent 需要看到部分结果及其限制。

终态只能确定一次，避免超时、取消和完成并发到达时互相覆盖。不能先报告 completed，再因为清理阶段收到取消改写为 cancelled。

### 5. 超时和取消必须处理清理

await 表示等待子执行；create_task 表示创建可追踪的协程任务。父 Run 取消时，要把取消传递给所属子任务，并等待子执行与资源清理完成。

shield 只能保护特定等待对象不被外层取消直接取消，不会强杀线程，也不能拿它让子任务无限脱离父生命周期。超时后应终止或取消可取消工作、排空必要清理，再回传明确的 timed_out。

生产有隔离执行循环等额外机制；教学若先采用更简单的执行部署，必须明确差异，不能声称已移植生产的完整跨循环实现。

## 六、后续参考实现的验收目标

第一条执行闭环至少包括：Lead Agent 注册 task、配置并查找一个内置角色、create_agent 创建子图、任务执行、结果配对回传、失败与超时区分、父取消后排空、服务关闭时不遗留执行任务。

真实执行能力接通前，不能只写配置类就宣称 Subagent 已完成。随后再增量引入并发委派、容量限制、事件展示和完整用量归因。持久批处理、跨进程恢复及用户可管理角色不属于第一条闭环。

## 七、本课先理解的五个问题

1. 主 Agent 为什么把任务交给另一个 Agent，而不是只读一份 Skill？
2. 新消息状态和共享工作空间分别解决什么问题？
3. 为什么 tool_call_id 不能当全局子执行 ID？
4. 为什么父 Run 取消后，不能只停止等待而留下子任务继续运行？
5. 为什么限制委派数量、限制实际并发和限制业务轮次是三种不同机制？
