# 阶段 6 第三课：Token 用量与预算

对应生产源码：

- `backend/packages/harness/deerflow/agents/middlewares/token_budget_middleware.py`
- `backend/packages/harness/deerflow/agents/middlewares/token_usage_middleware.py`
- `backend/packages/harness/deerflow/agents/lead_agent/agent.py`

参考实现位于 `middleware/token_budget.py`，由 `guards.py` 接入 create_agent。
这是运行保护能力，沿用生产中间件挂钩，适合留在教学 Harness 中。

## 用量从哪里来

模型适配器将服务商报告的用量写入 AIMessage.usage_metadata：

```python
{"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}
```

每次请求的 input 包括当次重新发送的历史上下文，因此多步调用的输入用量
需要累计。它不是“当前消息历史占多少 Token”，也不是字符数量。
Teacher 按生产预算算法累计 input + output。没有 usage 的消息不参与计数；
因此这是已报告用量的保护，不能保证实际账单的绝对上限，也不估算缺失用量。

## 生命周期

before_agent 把 checkpoint 恢复的旧 AIMessage 登记为已见，避免上次 Run 的
消费占用本次预算。after_model 按消息 ID 累计新增 input/output 差额；重复
扫描不重复计数，同一消息后补用量仍可计入。本次 context 保存计数，不写入
checkpoint，新 Run 使用新 context。保留最近消息 ID 对去重很重要。

达到 80% 时登记 pending，下一次 wrap_model_call 才追加 budget_warning。
此时工具结果已经配对，避免破坏 AIMessage(tool_calls) 与 ToolMessage 顺序。
如果模型请求失败，恢复 pending，让外层 LLM 重试仍能携带警告。

达到 100% 时替换最后一条 AIMessage，保留 ID，清除 tool_calls、
invalid_tool_calls、原始调用和正文调用块，并追加终止说明。Agent 安全结束，
context.stop_reason 为 token_capped。RunManager 最终 status 事件同时发布
stop_reason 和 token_usage。普通结束时 stop_reason 可以为空。

预算检查发生在模型响应之后，因此当前响应已经产生费用。硬停止只能阻止
继续调用工具或进入下一步模型调用，不能撤回本次消费。

## 本课范围与作业

Teacher 实现总 Token 预算、80% 警告、100% 停止、同步异步对称及 SSE 元数据。
生产版还支持输入/输出独立预算、Subagent 用量归因、同 run_id 跨图续跑和
共享实例并发保护，本课尚未实现。摘要将在下一课处理。

在 backend 独立实现并接入同等能力，手动或用确定性模型检查：

- 历史用量不算入新 Run；同一消息不重复计数；后补用量只加差额。
- 低于阈值正常执行，80% 后下次模型请求出现一次警告。
- 100% 时不执行新工具，最终 State 无残留工具调用字段。
- 同 thread 新 Run 获得新预算，不同 Run 计数隔离。
- 最终 SSE 发布 token_usage 和 token_capped；同步异步行为一致。

不要求作业使用测试类。区分代码检查、假模型运行与真实模型验证。
