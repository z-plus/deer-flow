# 第十阶段第三课：父子 Token 用量归因与预算回填设计

上一课的退出栈重构已提交并推送。Teacher 现已接通父子用量归因与预算回填，实际调用流程、源码导航与边界见 [实现讲义](stage-10-subagent-usage.md)。本文保留模块设计与生产阅读顺序。

## 一、模块解决什么问题

主模型的一次 task 调用会引起额外的子模型消费。目前子结果包含 token_usage，但父 TokenBudgetMiddleware 只累计父消息，最终用量不能代表父子总消费。

需要把执行用量沿可信结果传回，再归因到发起委派的主 AIMessage，使已有预算能够识别新增部分。不能把结果正文中的自然语言数字作为账单，也不能靠全局 tool_call_id 字典跨 Run 缓存用量。

本课采用生产的“终态结果传递 → 消息归因 → 差额统计 → 后续执行限制”思路，不引入一套语义不同的全局预扣系统。

## 二、生产模块分工

| 模块 | 职责 |
| --- | --- |
| SubagentTokenCollector | 按真实模型回调收集子执行消费，按模型调用 run_id 去重 |
| task 工具 / 子结果契约 | 将终态用量放入本次工具结果的可信元数据 |
| CompletedSubagentUsageMiddleware | 查找配对的父 AIMessage，回填用量并标记已归因 |
| TokenBudgetMiddleware | 按消息基线计算新增差额，发警告或阻止后续工具步骤 |
| RunJournal | 从外部用量记录生成运行观测统计，按 source_run_id 去重 |

消息预算与 Journal 是两个统计用途，不应把两路结果再次相加，制造重复账单。Teacher 没有完整生产 Journal，移植范围应明确，不能新增一个名字却不形成真实闭环。

## 三、具体流程

```text
父模型发出 task，父 AIMessage 用量为 P
    ↓
子模型执行，累计真实用量 C
    ↓
task 返回配对 ToolMessage，可信元数据携带 C
    ↓
生产 after_model 阶段，在主预算检查之前完成归因
    ↓
复制更新父委派 AIMessage：usage = P + C
同时标记 ToolMessage 已归因
    ↓
父预算重扫消息：原先 P 已计入，只新增 C
    ↓
更新最终统计，达到阈值则提醒/限制后续调用
```

不要误以为回填能撤销已经发生的模型消费。当前生产回填挂钩是 after_model，应按真实执行顺序说明：主图可能已经产生接收子结果后的下一次模型响应，再执行回填与预算检查。

## 四、用数字理解去重

假设父委派响应消耗 100，子任务消耗 300，父汇总响应消耗 50。

| 时点 | 消息用量或变化 | 父累计 |
| --- | --- | --- |
| 父委派完成 | 委派消息 100 | 100 |
| 子执行完成 | 子结果携带 300，等待回填 | 此时不能假称父已统计 |
| 下一次主模型响应及回填 | 委派消息变为 400，汇总消息为 50 | 100 + 新增300 + 新增50 = 450 |
| 重复处理同一结果 | 已归因印记，消息不再增加 | 仍为450 |

必须两层去重：归因印记防止将同一子结果反复写到父消息；预算 seen 基线避免重复扫描时再次累计完整消息。

一个父响应可以发出多个 task，多个子用量应合并到同一份消息更新中，不可分别复制原消息后最后一次覆盖前面的增量。

同一 thread 的下一用户 Run 不能重算历史消费。历史消息以基线登记，只有当前 Run 新增差额算本次预算；提供方重复的 tool_call_id 不能污染另一 Run。

## 五、统计与硬预算不是同一件事

归因回答“花了多少，属于哪次委派”；预算回填回答“将这些消费纳入父累计后，是否限制后续执行”。

它不是并发子任务开始前的额度预留：两个子任务同时运行时，父图尚未收到终态回填，各自可能继续消费。因此不能宣称严格保证整个问题绝不超过统一 Token 数。

真正的并发硬预算预留、增量协调和中途取消策略是额外设计，不会在本课偷偷实现后冒称与当前生产回填语义相同。

失败、取消或超时并不等于没有消费。生产 callback 收集可能早于最终 values 消息，收尾时仍要提取已报告的记录；缺少 usage 时不把估算当真实账单，也不把没有报告说成确认零消费。

## 六、阅读顺序

1. [生产 token_collector.py](../../../../backend/packages/harness/deerflow/subagents/token_collector.py)：看 on_llm_end 和调用 ID 去重。
2. [生产 task_tool.py](../../../../backend/packages/harness/deerflow/tools/builtins/task_tool.py)：看终态 token_usage_records 及结果元数据传递。
3. [生产 token_usage_middleware.py](../../../../backend/packages/harness/deerflow/agents/middlewares/token_usage_middleware.py)：先看 _attribute_completed_subagent_usage，再看 CompletedSubagentUsageMiddleware。
4. [生产 token_budget_middleware.py](../../../../backend/packages/harness/deerflow/agents/middlewares/token_budget_middleware.py)：看已有消息被补充用量后的差额计算。
5. [生产 lead_agent/agent.py](../../../../backend/packages/harness/deerflow/agents/lead_agent/agent.py)：核对中间件实际 hook 执行顺序，不仅看列表书写顺序。
6. [生产 journal.py](../../../../backend/packages/harness/deerflow/runtime/journal.py)：理解观测统计与消息预算不同的入口。

再对照 Teacher 的 [task_tool.py](../../harness/mini_deerflow/subagents/task_tool.py)、[executor.py](../../harness/mini_deerflow/subagents/executor.py) 和 [token_budget.py](../../harness/mini_deerflow/middleware/token_budget.py)，定位下一步接入位置。

## 七、后续参考实现的验收重点

需要覆盖：父子合计正确、同消息多委派合并、不重复归因、同 ID 跨 Run 隔离、checkpoint 历史不重算、失败/取消保留已报告用量、同步异步一致、阈值触发后不继续执行新工具，以及摘要前的更新顺序。

先读懂“100 → 400，预算只新增300”的例子，再写代码。前端统计展示属于后续接入，不用 UI 数字替代底层消息与执行行为验证。
