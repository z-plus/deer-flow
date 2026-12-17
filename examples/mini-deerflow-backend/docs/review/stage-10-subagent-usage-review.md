# 第十阶段第三课复习：父子 Token 归因与差额预算

## 一、设计思路

主 Agent 调用 task 会引起额外子模型消费，但原 TokenBudget 只统计主图 AIMessage。现在让子执行采集真实用量，将结果带回父图，归因到发起委派的 AIMessage，再复用已有消息差额预算。

这里不是重新计算供应商账单，也不是并发调用前预扣 Token。它汇总已报告消费，并根据累计值限制后续执行；已经发生的调用无法撤销。

## 二、模块分工

| 模块 | 职责 |
| --- | --- |
| subagents/token_collector.py | 每次子执行独立采集模型回调，按 source_run_id 去重 |
| subagents/executor.py | 给子图绑定采集器，清理后保存记录与累计快照 |
| subagents/task_tool.py | 将子用量放入 ToolMessage 元数据，finally 保存终态收据 |
| middleware/subagent_usage.py | 配对父委派消息，合并子用量并标记已归因 |
| middleware/token_budget.py | 对同一消息的已见基线求差额，更新 Run 累计并判断阈值 |
| subagents/usage.py | 校验用量结构，保存收据，最终补计未归因消费 |
| runtime/runs.py | 发布成功、失败、取消状态及最终消费 |

两个“更新”针对不同数据：SubagentUsage 更新 State 消息上的消费凭据；TokenBudget 更新 runtime.context 的 Run 级累计账本。修改消息不会自动更新预算账本。

## 三、具体调用流程

```text
父模型发出 task，主预算记录父消息消费 P
    ↓
子模型 on_llm_end 报告消费，采集器按实际模型调用 ID 去重
    ↓
子执行结束并清理资源，发布累计 C
    ↓
task 返回 ToolMessage，additional_kwargs 携带 C 与子执行 UUID
    ↓
父模型产生接收结果后的下一响应
    ↓
SubagentUsage.after_model 回填父委派消息：P → P + C
    ↓
TokenBudget.after_model 根据同消息已见 P，只新增 C
    ↓
更新统计，警告或清除后续工具调用，Run 终态发布用量
```

after_model 逆序执行。因此 guards 中 TokenBudget 在前、CompletedSubagentUsageMiddleware 在后，实际先回填再统计。

## 四、attribute_completed_usage 重点

函数先要求末尾是当前 AIMessage，然后从倒数第二条开始处理连续 ToolMessage，不扫描所有历史。

对有效 task 结果，根据 tool_call_id 向前查找最近包含同一 task 调用的 AIMessage；不是随便取上一条 AIMessage。

updates 保存“消息位置 → 更新副本”。同一个父响应可能委派多个任务，所以第二次合并要取 updates 中已有副本，不能从原消息重算覆盖前一次结果。

sources 以服务端执行 UUID 记录归因来源；ToolMessage 的已归因标记阻止重复处理。副本保留消息 ID，经 add_messages reducer 替换原消息。

失败结果也可能有合法消费，不能因为 ToolMessage.status 是 error 就一律忽略用量。

## 五、seen 到底比较什么

seen 是“AIMessage ID → 已统计输入、输出基线”。不是相邻两次模型调用相减，也不是当前消息减整个 Run 的总消费。

```text
消息A首次：输入100、输出20 → 新增100、20
消息B首次：输入200、输出30 → 新增200、30
再次扫描A：仍是100、20    → 新增0、0
消息A回填：变为350、70    → 新增250、50
```

新消息无基线，按零计算，全量计入。checkpoint 恢复的历史消息在 before_agent 登记基线，不计入本次消费；新模型请求重新处理历史产生的 input_tokens 仍全量计入。

## 六、100 → 400 的例子

父委派消耗100，子任务消耗300，父后续响应消耗50。

```text
父委派消息原为100，预算已计100
回填后父消息变为400，预算只新增300
当前父响应新增50
本次合计450
```

归因标记防止消息变成700；seen 防止重复扫描400再次累计400；child_counted 防止最终收据又把子300加一次。

## 七、取消为什么需要终态收据

父取消时，task 会先排空子清理，再传播 CancelledError，不会正常返回一条成功 ToolMessage。但模型可能已经报告消费。

task 的 finally 将子执行快照按服务端 UUID 保存到父 runtime.context。RunManager 收尾调用 finalize_usage，补计没有通过消息预算累计的收据。

正常消息已回填并计数的 UUID 保存在 child_counted，收尾不会重复增加。finalize_usage 只用于最终补计，不应在图继续运行时随意调用，否则会破坏后续差额统计的时机。

## 八、摘要与并发边界

最近一批未归因工具调用与结果由摘要的配对保护保留到下一次 after_model。更早的已统计消息后来被压缩，不会倒扣 Run context 中的累计。

多个子任务并行消费时，父图可能尚未收到终态回填，因此不是严格共享硬额度。输入输出统计也依赖供应商报告，缺失 usage 不用字符估算冒充账单。

子采集器可收集子图内部摘要的回调消费；主图摘要等完整服务级计费归因尚未全部移植，不能宣称统计等于完整服务商账单。

## 九、源码导航

按顺序阅读你的代码：

1. [token_collector.py](../../harness/mini_deerflow/subagents/token_collector.py)
2. [executor.py](../../harness/mini_deerflow/subagents/executor.py)
3. [task_tool.py](../../harness/mini_deerflow/subagents/task_tool.py)
4. [subagent_usage.py](../../harness/mini_deerflow/middleware/subagent_usage.py)
5. [guards.py](../../harness/mini_deerflow/middleware/guards.py)
6. [token_budget.py](../../harness/mini_deerflow/middleware/token_budget.py)
7. [usage.py](../../harness/mini_deerflow/subagents/usage.py)
8. [runs.py](../../harness/mini_deerflow/runtime/runs.py)

生产对照：[token_collector](../../../../backend/packages/harness/deerflow/subagents/token_collector.py)、[token_usage_middleware](../../../../backend/packages/harness/deerflow/agents/middlewares/token_usage_middleware.py)、[token_budget_middleware](../../../../backend/packages/harness/deerflow/agents/middlewares/token_budget_middleware.py)。

## 十、验收结果与曾遗漏的收尾环节

现有作业测试44项通过、1项跳过；本课11项定向检查全部通过。覆盖归因、差额、历史基线、摘要配对、同步异步父子图及子任务失败/取消消费快照，也确认父取消的终态事件包含已报告用量。

曾遗漏：runtime/runs.py 没有调用 finalize_usage，导致收据虽然保存，却没有进入最终统计。目前已补齐：completed 发布前完成补计，failed/cancelled 状态数据也附上补计结果。复习时特别注意“保存收据”与“最终发布”是两步，缺一不能形成闭环。

验收使用本地假模型与实际图执行，不调用在线供应商；不代表完整供应商账单、PostgreSQL 或远程沙箱已实测。

面试自测：为什么回填父 AIMessage？为什么不是相邻模型调用相减？为什么三种 ID 各司其职？为什么两层消息去重之外还需要终态收据？为什么预算回填不等于预扣硬上限？
