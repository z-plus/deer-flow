# 阶段 6 第二课：模型错误处理

## 对应 DeerFlow 源码

- `backend/packages/harness/deerflow/agents/middlewares/llm_error_handling_middleware.py`
- `backend/packages/harness/deerflow/agents/middlewares/model_response.py`
- `backend/packages/harness/deerflow/agents/lead_agent/agent.py` 的中间件组装。

Teacher 继续使用 LangChain `create_agent()` 的 `wrap_model_call` 和
`awrap_model_call` 接入点，不在 RunManager 或模型 Provider 中复制重试逻辑。

## 模型错误与工具错误的区别

工具错误发生在已经生成 `tool_calls` 之后，必须返回与
`tool_call_id` 配对的 `ToolMessage`。模型错误发生在生成助手消息
时，最终降级结果是 `AIMessage`，不存在工具调用 ID。

## 错误分类

本课只对短暂性错误重试：

- HTTP 408、409、425、429、500、502、503、504、529；
- 连接、超时、服务繁忙等明确可恢复信号；
- 模型正常结束但没有正文和工具调用的空响应。

认证、权限和额度错误不会因立即重试而恢复，因此直接返回
用户可见的降级消息。其他未知错误也不盲目重试，避免放大
稳定的配置或程序缺陷。

## 重试语义

`max_attempts` 表示总尝试次数，不是额外重试次数。默认三次：

```text
第 1 次调用失败
  → 等待 0.25s
第 2 次调用失败
  → 等待 0.50s
第 3 次调用失败
  → 返回降级 AIMessage
```

空响应的额外预算保存在本次 Run 的 `runtime.context` 中，最多
自动重试一次，不会在同一 Run 的后续模型步骤重置。

## 降级消息

最终错误返回普通 `AIMessage`，并带有结构化标记：

```python
additional_kwargs={
    "deerflow_error_fallback": True,
    "error_reason": "transient",
    "error_type": "ProviderError",
    "error_detail": "server busy",
}
```

这使 Agent 能够安全完成，同时让 Subagent、RunManager 或后续监控能
区分正常回答和错误降级。应用层不需解析自然语言文本。

## 控制信号和取消

`GraphBubbleUp` 是 LangGraph 的控制流，必须继续抛出。
`asyncio.CancelledError` 属于 `BaseException`，不会被 `except Exception`
捕获，因此取消可以继续到达 RunManager。

## 本课边界

本课没有纳入生产版的进程级模型并发限制、熔断器、带抖动的
退避、`Retry-After` 日期解析、重试事件和复杂供应商错误提取。
这些属于生产强化，不得将本课的简化实现宣称为完整对齐。

## 作业与验收

在 `mini-deerflow-backend` 独立实现模型错误中间件：

- 短暂性错误在有界次数内恢复时，返回真实模型结果。
- 认证和额度错误只调用一次模型。
- 重试耗尽返回带 `deerflow_error_fallback` 的 `AIMessage`。
- 空响应每个 Run 最多自动重试一次。
- `GraphBubbleUp` 和取消信号继续传播。
- `wrap_model_call` 与 `awrap_model_call` 语义一致。

本教学项目代码正确性优先，不强制作业使用 test 类。
