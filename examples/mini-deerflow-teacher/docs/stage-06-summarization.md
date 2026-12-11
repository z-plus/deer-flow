# 阶段 6 第四课：上下文摘要

## 生产源码与教学范围

对照 `backend/packages/harness/deerflow/agents/middlewares/summarization_middleware.py`
中的 `_prepare_compaction`、`compact_state/acompact_state`、`_maybe_summarize`
以及 `_preserve_required_context`；摘要请求注入对应
`durable_context_middleware.py` 的职责。上下文压缩属于 Harness 的 Agent 核心
能力，参考实现放在教学中间件，不另建扩展包。

本课独立实现上述流程，保留 create_agent 挂钩。生产会使用 LangChain 的
消息分区基础能力并加上 DeerFlow 自定义语义；Teacher 用明确的切点检查
实现保留窗口，不直接套用内置默认摘要行为。

## 阅读顺序

1. `agents/thread_state.py`：summary_text 是覆盖型 State 字段。
2. `middleware/summarization.py`：准备、生成、提交、请求注入。
3. `middleware/guards.py` 与 `agents/lead_agent/graph.py`：模型依赖注入。

## 执行流程

before_model 在真正调用主模型前估算当前历史和已有摘要的 Token 数。默认
达到 12000 时触发；默认保留末尾 8 条消息。如工具调用与结果跨越切点，
将切点前移，直到完整保留配对。系统消息、最新 HumanMessage 也保留。
Teacher 暂无隐藏用户消息和动态上下文标记，因此最新 HumanMessage 表示
当前用户请求；以后加入这些能力时要像生产一样使用真实用户消息判定。

待压缩历史按原顺序序列化，连同已有摘要交给摘要模型。内部模型绑定
TAG_NOSTREAM，避免摘要成为前端的助手回答。生成非空有效正文后，一次返回
RemoveMessage(REMOVE_ALL_MESSAGES)、保留消息及 summary_text。
State reducer 完成替换，checkpointer 同时保存新摘要和消息窗口。

wrap_model_call 从 State 读取 summary_text，作为用户级事实提醒注入本次
请求，不在 messages 中持久追加重复摘要。这样即使下次不触发压缩，模型
仍然知道此前内容。已有摘要会在下一次压缩时参与合并。

普通摘要异常、空摘要、降级错误消息或工具调用结果都不提交删除更新。
GraphBubbleUp 和异步取消继续传播。生成失败保留历史不代表后续模型一定
成功：原始上下文仍可能过大，最终调用可能由模型错误中间件降级。

## 与 Token 预算的关系及限制

摘要阈值是上下文大小估算；上一课预算是已报告消费累计。摘要不能退还
已消费 Token，也不能把之前的用量累计清零。
内部摘要调用本身产生费用，本课预算尚未归因它的消费，不是完整计费统计。
近似计数也不是供应商精确 tokenizer，未纳入工具 schema 和完整系统提示开销。

本课采用一次摘要请求；生产还包含分块归并、多模型回退、输入边界、PII
处理、记忆钩子、任务连续性归档、遥测和失败冷却。这些未实现，不宣称
完整生产对齐。当前保存器是内存型：checkpoint 支持同进程会话恢复，
重启持久恢复留到持久化阶段。

## 作业验收

在 backend 独立实现同等流程，并写中文注释：

- 阈值以下不调用摘要模型；达到阈值压缩旧历史。
- 保留当前问题、系统消息与跨切点的完整工具调用配对。
- 摘要成功后旧消息被替换，summary_text 进入 checkpoint。
- 后续模型请求包含已有摘要；再次摘要合并旧摘要。
- 摘要失败/空白不删除原历史；控制信号和取消透传。
- 同步和异步都接入 create_agent，内部摘要不作为正文流向用户。

无需强制作业测试类。确定性模型运行、编译检查和真实 API 验证应分别说明。
