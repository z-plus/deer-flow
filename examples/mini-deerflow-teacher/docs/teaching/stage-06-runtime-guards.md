# 阶段 6 第一课：工具异常与重复调用检测

## 对应 DeerFlow 源码

- `backend/packages/harness/deerflow/agents/middlewares/tool_error_handling_middleware.py`
- `backend/packages/harness/deerflow/agents/middlewares/loop_detection_middleware.py`
- `backend/packages/harness/deerflow/agents/middlewares/tool_call_metadata.py`
- `backend/packages/harness/deerflow/agents/lead_agent/agent.py` 的中间件组装。

Teacher 使用独立实现，不导入生产 deerflow 包，仍由 create_agent(middleware=...) 组装。
不使用模型调用次数限制代替重复调用检测，不使用重试中间件代替工具异常边界。

## 阅读顺序

1. `middleware/tool_error_handling.py`：同步与异步工具调用包装。
2. `middleware/loop_detection.py`：after_model 检测、wrap_model_call 延迟注入。
3. `middleware/guards.py`：创建中间件链。
4. `agents/lead_agent/agent.py`：向 create_agent 注入。

## 工具异常边界

普通工具异常被转换为 status="error" 的 ToolMessage，保留工具名称与原始
tool_call_id；模型可以调整参数或解释失败。工具失败不必意味着 Run 失败。
GraphBubbleUp 属于 interrupt 等框架控制流，必须继续抛出。异步取消也继续传播。
本课不添加自动工具重试。

## 重复调用检测

after_model 将完整工具名和参数序列化，并排序调用集合，在最近 20 次带工具调用的
模型响应中计数。调用 ID 不参与比较。默认第三次重复发出警告，第五次强制结束。

警告不能插到 assistant(tool_calls) 和对应 ToolMessage 中间，否则会破坏模型
接口的消息配对约束。after_model 只登记待发送警告；下一次 wrap_model_call 才
把 HumanMessage(name="loop_warning") 追加到已含工具结果的请求末尾。

达到停止阈值时替换最后一条 AIMessage，保留消息 ID，清除 tool_calls、原始
additional_kwargs 调用以及内容块中的调用。没有待执行工具后 Agent 自然结束。
这属于受保护完成，不是异常失败；context 中的 stop_reason 为 loop_capped。

Teacher 的 RunManager 每次执行创建独立 context，因此检测状态不会串到其他
Run，也不会写入 checkpoint。后续同 thread 新消息使用新的检测窗口。

## 本课明确范围

本课覆盖普通工具异常，以及“相同工具调用集合”的警告和停止链路。生产版还有
独立的工具频率检测、文件工具参数归一化、审计、跨图续跑预算与配置集成，这些
未在本课实现。模型错误处理、Token 用量预算和摘要属于后续课次。

## 作业与手动验收

在 mini-deerflow-backend 实现上述两个自定义中间件，通过工厂接入现有 Agent。
注释使用中文，不要求测试类。

- 普通回答和成功工具调用仍然正常。
- 故意抛出 ValueError 的教学工具产生 error ToolMessage，模型可继续回答。
- 用确定性模型连续返回相同调用，观察第三次之后的下一次模型请求出现警告。
- 第五次相同调用后不再执行工具，最终 State 的 AIMessage 没有残留调用字段。
- 同 thread 的下一次 Run 不继承上次循环计数；不同 thread 并发也互不影响。
- 同步 invoke 与异步 astream 均使用对应挂钩。

注意：messages 模式可能已向 SSE 客户端发送模型原始块，after_model 修改的是
最终 State。要让前端准确显示保护终止原因，应消费下面 RunManager 发布的
status.stop_reason，而不能仅依据原始模型块判断工具是否真正执行。
