# 第十阶段第三课：父子 Token 用量归因与预算回填

## 一、模块设计

上一课子执行只返回自己的消费，主图预算只累计父消息。本课把子消费纳入父 Run 统计，沿用 DeerFlow 的生产链路：真实模型回调采集 → 终态工具结果元数据 → 父消息归因 → 消息差额预算。

另外处理取消路径：取消不返回普通工具结果，但已经发生的消费不能丢失。Teacher 用父 runtime.context 的 Run 级终态收据账本兜底，生产的对应职责由完整 RunJournal 等观测链路承担；本课没有假造一套持久 Journal。

| 模块 | 职责 |
| --- | --- |
| subagents/token_collector.py | 按模型调用 run_id 收集真实回调用量，每个子执行独立 |
| subagents/usage.py | 用量校验、元数据键、终态收据与最终去重补计 |
| subagents/executor.py | 给子图绑定采集器，在清理结束后发布快照 |
| subagents/task_tool.py | 配对结果携带可信子用量；异常/取消 finally 仍保存收据 |
| middleware/subagent_usage.py | 将最近一批子用量回填到父委派 AIMessage |
| middleware/token_budget.py | 继续按消息差额累计，记录哪些收据已算入 |
| runtime/runs.py | 成功、失败、取消状态事件都携带已报告的父子累计 |

调用过程中不建立全局 tool_call_id 用量字典，不解析工具正文数字，也不把两条统计路径的累计相加。

## 二、完整调用流程

```text
父模型发出 task，委派消息用量 P 已计入父预算
    ↓
子图的 on_llm_end 回调记录本次子消费 C
    ↓
子图结束或取消，完成租约与模型连接清理
    ↓
SubagentResult 保存 token_usage_records 与 token_usage
    ↓
task finally 保存 Run 级终态收据
正常返回时 ToolMessage.additional_kwargs 同时携带 C 和执行 UUID
    ↓
父模型产生接收结果后的下一条响应
    ↓
CompletedSubagentUsageMiddleware.after_model
按 tool_call_id 配对，复制更新父委派消息：P → P + C
标记 ToolMessage 已归因
    ↓
TokenBudgetMiddleware.after_model
按已见基线计算差额，只新增 C 和当前父响应消费
    ↓
警告或清空后续工具调用，最终 status 发布父子合计
```

父取消路径不伪造 ToolMessage。service.wait 先取消并排空子执行，再传播 CancelledError；task 的 finally 保存已报告收据。RunManager 发布 cancelled 时，补入没有被消息预算计数的收据。

## 三、源码阅读顺序

1. [usage.py](../../harness/mini_deerflow/subagents/usage.py)：先看三个用量字段与 normalize_usage，再看 record_receipt 和 finalize_usage。
2. [token_collector.py](../../harness/mini_deerflow/subagents/token_collector.py)：看 on_llm_end、source_run_id、snapshot、total。
3. [executor.py](../../harness/mini_deerflow/subagents/executor.py)：看 callbacks=[collector] 和 finally 内取快照的位置。
4. [task_tool.py](../../harness/mini_deerflow/subagents/task_tool.py)：看结果元数据，以及同步/异步工具的 finally。
5. [subagent_usage.py](../../harness/mini_deerflow/middleware/subagent_usage.py)：看最近工具批次、最近配对 AIMessage、多结果合并及已归因标记。
6. [guards.py](../../harness/mini_deerflow/middleware/guards.py)：理解 after_model 的逆序执行。
7. [token_budget.py](../../harness/mini_deerflow/middleware/token_budget.py)：看 seen 差额与 child_counted。
8. [runs.py](../../harness/mini_deerflow/runtime/runs.py)：看完成、失败、取消三种最终事件的用量。

## 四、为什么不能只用最终 AIMessage 的用量

子任务可能多次调用模型，也可能因工具错误、超时或取消而没有最终 AIMessage。模型回调可能已经报告消费，但图的 after_model/最终 values 尚未完成。

所以每次子执行独立创建 SubagentTokenCollector，并通过 RunnableConfig 的 callbacks 传给子图。回调按真实模型调用 run_id 去重；同一回调重复到达不再增加，重试产生新的模型调用 ID 则按新调用记录。

采集器也会看到子图内部摘要模型的回调；它们确实消耗模型用量，不能因为 TAG_NOSTREAM 不在用户流中展示就当成免费。当前父主图独立摘要消费的完整观测归因尚未扩展，不能把本课统计宣传成服务商账单的绝对完整镜像。

回调可能在线程池运行，RLock 保护记录与快照。snapshot 返回副本；total 从这些记录求和，不再与子图 token_usage 累计相加，否则同一模型消费会重复。

没有报告时保留空字典，不把未知消费标成确认零消费。元数据协议要求 input_tokens、output_tokens、total_tokens 都是非负整数，拒绝 bool、负数和非法形状。

## 五、三个 ID 的区别

| ID | 用途 |
| --- | --- |
| 模型 callback run_id / source_run_id | 标识一次真实模型调用，采集器去重 |
| SubagentResult.task_id | 服务端子执行 UUID，终态收据去重 |
| ToolMessage.tool_call_id | 与父 AIMessage 的 task 调用配对 |

一个子执行可以包含多个模型调用；一个父响应可以委派多个子执行。提供方 tool_call_id 可跨 Run 重复，所以归因依据本次消息邻接关系，收据依据服务端 UUID，而不是全局提供方 ID 缓存。

## 六、父消息怎样回填

生产协议键 subagent_token_usage 保存结构化用量，subagent_token_usage_attributed 表示结果已归因。Teacher 同时保留之前的 subagent_result，兼容原结果读取。

归因只处理紧邻当前 AI 响应之前的一批 ToolMessage，向前查找最近匹配的 task 调用。失败状态不等于零消费，因此 error ToolMessage 也可携带可信用量。

复制更新而不是原地修改：保留消息 ID，交给 add_messages reducer 替换旧消息。多个 task 指向同一父 AIMessage 时，在已创建的副本上继续合并，避免最后一个子结果覆盖前面的回填。

Teacher 额外在父消息 subagent_usage_sources 中保存服务端执行 UUID 和对应快照，连接消息预算与收据去重；这不是另加一份消费总额。

## 七、用数字理解两层去重

父委派 100，两个子任务分别 200、100，父后续响应 50：

```text
先计入父委派：100
回填父委派：100 → 400
预算 seen 里已见100，因此只新增300
再计当前父响应50
最终：450
```

第一层：ToolMessage 的已归因标记，避免重复增加父消息。

第二层：TokenBudget 的消息 ID → 已见用量基线，避免反复扫描400时每次都加400。

收尾还有一层交叉去重：预算已经扫描父消息里的子执行来源，child_counted 就记录这些 UUID。finalize_usage 只补未计入的终态收据，不把消息统计450再加一遍子300。

同一 thread 下次用户 Run 的历史消息先登记为 seen 基线，不重新计费；下次请求自身的新 input_tokens 仍正常计入。它代表新模型调用重新处理历史的真实消费，与历史消息自己的旧消费不同。

## 八、为什么中间件顺序很重要

guards 中先放 TokenBudgetMiddleware，再放 CompletedSubagentUsageMiddleware。因为 LangChain after_model 按中间件列表逆序执行，实际顺序是先回填、再扫描预算。

如果顺序反了，父预算会晚一轮才看到子消费，甚至最终回答已经结束而预算还没更新。同步和异步 hook 使用同一归因逻辑，不能只修 Gateway 的异步路径。

本课没有把回填移到 before_model：与生产一致，在下一父响应后的 after_model 执行。因此主模型接收子结果的这次调用可能已经消费，预算只能阻止后续步骤，不能撤销它。

## 九、摘要为什么不会丢最近一次未归因结果

现有 SummarizationMiddleware 截取末尾窗口时，会把跨 cutoff 的 AI 工具调用和 ToolMessage 完整保留。下一模型响应之前，最近一批 task 请求与结果不会被切断，因此能留到 after_model 回填。

更早的任务已经在前一次响应后完成回填并被预算计数；后来摘要删除这些消息，不会倒扣运行 context 中的累计。此行为由定向测试检查，不依赖自然语言摘要猜测账单。

## 十、失败、超时、取消后的统计

子执行器的 finally 在清理后取得回调快照，即使没有正常最终输出也保留已报告消费。task 工具 finally 将结果保存到父 Run 的收据账本。

正常或子失败返回的工具结果可走消息回填。父 Run 取消、图控制信号或其他异常导致没有正常回填机会时，RunManager 在最终状态发布前补计收据。它只发布已经发生消费，不在取消后继续调模型或伪造成功。

最终 completed、failed、cancelled status 都可携带 token_usage。数据库事件桥会按已有规则持久化事件；本课没有给 RunSnapshot 增加独立账单表。

## 十一、边界：这不是并发预扣硬预算

子结果终态回传后才回填父预算；并发运行中的子任务可能尚未报告终态消费。达到阈值时已发生的调用不会回滚，也没有服务商级消费预留。

因此正确表述是“父累计包含已报告子消费，并用于后续警告与停止”，不是“保证整个问题绝不超过某个 Token 数”。原子预算预留、增量协调和完整计费归因属于后续设计，不能悄悄改变本课生产对齐语义。

## 十二、生产对照与验证

生产入口见 [设计讲义](stage-10-subagent-usage-design.md)：token_collector.py、status_contract.py、task_tool.py、token_usage_middleware.py、token_budget_middleware.py 和 RunJournal。

本课将生产 CompletedSubagentUsageMiddleware 的职责单独提取为 Teacher middleware/subagent_usage.py，并用 Run 级收据补足未移植完整 Journal 的取消统计。没有复制生产事件分析、缓存命中计费和多模型价格计算。

[tests/test_subagent_usage.py](../../tests/test_subagent_usage.py) 验证多子任务合并、消息副本、重复处理去重、跨 Run 同调用 ID、历史基线、回调去重、未知用量、摘要配对、同步/异步真实父子图、预算拦截副作用、checkpoint 后续 Run、失败/超时/取消记录及 RunManager 终态发布。

验证使用假模型与临时本地工作空间，不调用在线模型，不宣称 PostgreSQL、远程沙箱或完整服务商账单已实测。
