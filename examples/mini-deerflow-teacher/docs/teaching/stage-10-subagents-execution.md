# 第十阶段参考实现：普通 Subagent 委派闭环

Gateway 资源组织已在 [第二课](stage-10-exit-stack.md) 改用 AsyncExitStack；下文子任务执行与关闭依赖保持不变。

用量进度：第三课已接通 [父子用量归因与预算回填](stage-10-subagent-usage.md)，下文关于“尚未合并用量”的描述是第一课历史边界，以第三课为准。

## 一、模块设计

本课接通普通 task 委派：主 Agent 提出有明确边界的任务，子 Agent 使用独立消息与运行 context 执行，主 Agent 取得结构化结果继续汇总。子执行仍通过 LangChain create_agent 运行，不手写模型与工具循环。

| 模块 | 职责 |
| --- | --- |
| subagents/config.py | 一个 general-purpose 内置角色及角色查找 |
| subagents/task_tool.py | 主模型工具入口、身份校验、总委派限制、结果配对 |
| subagents/runtime.py | 独立线程和事件循环、实际并发容量、执行登记、取消及停止排空 |
| subagents/executor.py | 子图组装、业务轮次限制、结果与用量收集、资源清理 |
| Gateway lifespan | 创建服务、注册 task，关闭时按依赖顺序排空 |

本课角色只有一个，因此注册查找集中在 config.py，没有假造一个只转发调用的 registry 模块。生产的多角色注册、配置合并和托管角色接口另有独立 registry.py。

目录服务可以共享，子模型客户端不能把父图已使用的异步客户端直接跨循环复用。Gateway 给 task 工具传入模型工厂；子执行器在自己的循环中创建同配置的新模型，并在结束时关闭其连接池。

## 二、从哪里开始看

所有下列路径指向 Teacher：

1. [SubagentConfig](../../harness/mini_deerflow/subagents/config.py)：角色提供什么能力，为什么禁止继续委派。
2. [task_tool.py](../../harness/mini_deerflow/subagents/task_tool.py)：先看 submit，再看同步 task 与异步 atask。
3. [executor.py](../../harness/mini_deerflow/subagents/executor.py)：先看状态和结果，再看 run 中的 create_agent、ainvoke 与 finally。
4. [runtime.py](../../harness/mini_deerflow/subagents/runtime.py)：先看 submit → _run → wait，再看 cancel、stop 和 _boot。
5. [Gateway app.py](../../app/gateway/app.py)：服务的 start、工具注册与关闭顺序。
6. [agent_runtime.py](../../app/gateway/agent_runtime.py)：重建主图时复用服务与工具，subagents 配置保持启动快照。

生产设计对应见 [第一课设计讲义](stage-10-subagents-design.md)，那里列出了当前仓库真实源码。

## 三、具体调用流程

```text
lifespan
  → 初始化数据库与 Sandbox Provider
  → 创建主模型、文件工具与 SkillCatalog
  → 创建 SubagentRuntime，start 独立事件循环线程
  → create_task_tool 注册到主 Agent

主 Run 执行
  → 主模型请求 task(prompt, subagent_type)
  → 工具校验运行身份、角色、总委派次数与父技能引用
  → 创建独立子 context，只保留 user_id/thread_id
  → Runtime.submit 生成服务端执行 ID，向子循环提交调度回调
  → 子循环创建 asyncio.Task，等待执行容量
  → Executor 创建新模型，组装中间件和 create_agent
  → 新 HumanMessage(prompt) + 已加载技能引用进入子图
  → ainvoke 执行模型和工具，收集结果
  → finally 释放子 Sandbox 租约、关闭子模型客户端
  → 确定终态，通知跨线程 Future
  → 主工具返回与父 tool_call_id 配对的 ToolMessage
  → 主 Agent 继续汇总
```

子图 checkpointer=False。父对话保存 task 的结果消息；不会把子 AI/工具完整轨迹拼进父 messages，也没有给子图增加一份可恢复数据库会话。

本课只传显式任务 prompt，不自动复制父聊天历史。需要的事实和交付要求应写进 prompt；生产的上下文快照、上传边界等留到后续。

## 四、异步执行的关键概念

### 1. 为什么有两个循环

Gateway 的循环处理主请求、主模型和 SSE；SubagentRuntime 的线程拥有自己的事件循环，运行子模型和子工具。本课保持生产普通委派的隔离执行边界，未实现生产全部全局执行注册与隔离服务管理。

不能在 Gateway 线程直接操作子循环所属 asyncio.Task。submit 使用 call_soon_threadsafe，在子循环创建 Task；cancel 也向所属循环提交取消回调。

调度回调使用全新的 contextvars.Context，避免继承父图的流写入器、回调或跨循环资源。必要业务数据通过显式参数传递。

### 2. Future 和 Task 的区别

Execution.task 是子循环中的 asyncio.Task，代表真正运行的协程。Execution.done 是 concurrent.futures.Future，作为线程之间的完成通知。

异步父工具通过 asyncio.wrap_future 把通知变成自己循环可 await 的对象；同步父工具通过 done.result() 等待。同步工具不得在子循环线程内调用自身，否则会阻塞等待自己完成；本课子工具清单已移除 task。

不能直接取消 done Future 来代表取消执行。Future 可能先报告 cancelled，但子任务仍持有文件操作或连接资源。必须向实际 Task 发取消，等清理完成后再发 done 通知。

### 3. shield 与排空

Runtime.wait 使用 shield，防止父取消直接污染跨线程完成通知。收到父取消后：

```text
父 waiter 收到取消
    → Runtime.cancel 向子循环发取消
    → 子执行器进入 finally
    → 释放子租约、关闭模型连接
    → done 真正完成
    → 父 waiter 传播原取消
```

await_drained 使重复取消也不会跳过清理。shield 不会强杀线程、回滚写文件，或自动等待所有后台任务；显式保留引用、发送取消、等待完成才构成闭环。

## 五、身份、消息和资源边界

SubagentResult.task_id 是服务端 UUID，external_task_id 保存父模型提供的 tool_call_id。即使两个父任务产生相同 tool_call_id，它们的执行 ID 仍不同。

子 context 不复制父 `_sandbox_lease_id`、读后写证据、Token 预算字典或委派计数。相同 user_id/thread_id 会在 Provider 中取得同一授权工作空间的另一个引用；子 finally 只释放自己的租约。

独立消息不等于独立文件目录。因此并行子任务应使用不重叠的修改范围与产物路径。文件工具已有同 Sandbox 锁，但锁不等于业务级合并冲突解决方案。

父 skill_context 被深拷贝到子初始状态，子策略按可信目录重新判断。父已加载技能的工具限制也会先过滤子工具，不能靠 task 恢复被移除的能力。子图可以加载可见 public 技能，但始终受初始传入工具范围约束；不支持生产完整用户级技能存储。

## 六、状态与预算

状态为 pending、running、completed、failed、cancelled、timed_out。先结束执行与资源清理，再确定终态并发完成通知；finish 只允许首次终态写入。

普通错误成为失败结果，父模型能解释或调整。GraphBubbleUp 保持向父图传播；父协程取消排空后仍然抛 CancelledError，不会伪装成成功工具结果。

| 配置 | 含义 |
| --- | --- |
| enabled | 是否给主 Agent 注册 task |
| timeout_seconds | 本课从提交开始计时，包含等待容量；超时后仍等待清理 |
| max_turns | 子图 after_model 响应轮数上限，不是循环检测 |
| max_concurrent | 子循环内同时真正执行的任务数量 |
| max_total_per_run | 一个父 Run 的委派尝试上限，和并发数不同 |

达到业务轮次且还有工具调用时，清除后续工具调用，保留可用部分文本，stop_reason=turn_capped。有可用部分结果可以 completed；没有可用输出则 failed。

图另设 recursion_limit=10000 作为独立安全阀，达到时返回 graph_capped，不将这个数字冒充业务轮次换算。本课与生产的 turn_budget.py 动态换算不同：业务上限由独立响应计数执行。

子模型报告的 Token 用量记录在 subagent_result.token_usage；未报告时不会猜测。当前父 Run 最终 token_usage 仍是主图原统计，尚未合并子用量，不能当父子总账单或统一共享预算。用量归因和共享预算是下一步。

## 七、Gateway 生命周期和配置

所有子服务由 lifespan 创建，保存在 app.state.subagent_runtime。它不是模块导入时启动的全局线程。

关闭顺序：停止并排空主 Run → 兜底取消和排空子执行 → 停止并 join 子循环线程 → 关闭 Sandbox Provider → 关闭事件桥及数据库。

subagents 配置和子工具捕获的配置均为启动快照。子中间件也使用此快照；当前修改主图可热加载的参数不会自动重建 task 工具内部的子执行配置，需重启以同步。不要把已有主图热更新描述为父子配置全量热切换。

配置模板已有 subagents 段。本地 config.yaml 未添加时使用校验模型默认值，不需要环境变量；修改该段后重启。关闭 enabled 后不启动子服务，也不注册 task。

## 八、当前范围与生产差异

已接通：普通 general-purpose 委派、独立消息与循环、模型工厂、文件工具、技能限制继承、结构化结果、独立用量、轮次和并发/总数限制、超时、取消与停止排空。

未接入：前端 task 进度卡片和专用 task_* 事件、完整子流转发、全量证据与报告、父子共享 Token 预算、角色管理、持久批处理、跨进程恢复、生产的完整全局后台注册及审批机制。

本课任务结果通过父 ToolMessage 和 checkpoint 返回，不应宣称已提供子任务数据库续跑。SSE 保持已有主 Run 事件契约，尚未新增专用子事件协议。

## 九、如何体验与验证

启动 Teacher 后，可要求“把配置模块的独立分析交给 general-purpose 子助手，说明设计和入口，主助手再汇总”。是否委派由在线模型判断；task 的描述明确要求有实质分工收益才委派，不能只因任务复杂就拆分。

离线检查见 [test_subagents.py](../../tests/test_subagents.py)：真实父子 create_agent 工具循环、同步与异步、独立消息、服务端 ID、文件产物、轮次限制、容量等待取消、超时、重复取消、失败、Gateway SSE 请求及 checkpoint 结果、服务关闭线程退出。

这些测试使用假模型和临时本地文件，不证明真实供应商模型效果、PostgreSQL 服务、RemoteSandbox 或跨进程恢复已验证。
