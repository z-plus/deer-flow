# DeerFlow 上下文摘要：原理、源码与面试复习

本文依据当前仓库源码整理。Teacher 的基础摘要已实现；分块摘要、模型回退、
记忆钩子在本文解释生产方案，没有因此加入 Teacher 运行代码。

## 1. 为什么需要摘要

Agent 每次请求模型都需要携带工作上下文。随着用户消息、助手分析、工具参数
和工具结果累积，请求会越来越大，造成输入费用增加、延迟升高和上下文溢出。
摘要把较早的消息压缩成事实概要，同时保留近期消息供模型继续推理。

摘要是有损压缩，不保证保留每一个细节，也不等于数据库归档或长期记忆。

| 概念 | 关注对象 | 生命周期与用途 |
| --- | --- | --- |
| Token 预算 | 一次 Run 已报告的累计消费 | 防止任务无限执行，超限后停止继续调用 |
| 上下文大小 | 下一次请求需要携带的内容 | 判断是否需要摘要，通常使用估算计数 |
| summary_text | 较早消息的事实摘要 | thread State 字段，随 checkpoint 恢复 |
| 完整聊天记录 | 用户实际看到的原始对话 | 应独立保存，不依赖压缩后的 Agent messages |
| 长期记忆 | 经筛选的长期事实与偏好 | 由记忆系统维护，可能供后续会话使用 |

用户新建 Run 后消费预算可重新开始，但同 thread 的已有摘要应继续保留。
摘要本身也需要调用模型并产生费用；Teacher 当前预算没有归因这部分内部调用。

## 2. 总体调用链

```text
Gateway lifespan 创建模型、checkpointer 和 Agent
  → create_agent(middleware=...)
  → 恢复当前 thread State
  → before_model / abefore_model
      → 估算当前 messages + 已有摘要的大小
      → 划分待压缩消息与保留消息
      → 生成或逐块合并摘要
      → 全部成功后触发压缩前钩子
      → 返回消息替换与 summary_text 更新
  → State reducer 应用更新，checkpoint 保存状态
  → wrap_model_call / awrap_model_call
      → 从 State 读取摘要，临时注入本次模型请求
  → 主模型生成回答或工具调用
```

生产中摘要生成与摘要注入分属不同职责：Summarization 负责压缩，
DurableContext 负责持久上下文的请求注入。Teacher 为便于学习，在同一个
摘要中间件的不同挂钩中完成两项职责。

## 3. 触发条件与 Token 计数

Teacher 使用 `count_tokens_approximately` 默认估算消息大小：

```python
if token_counter(messages_and_previous_summary) >= trigger_tokens:
    # 开始准备压缩
```

`token_counter` 是可调用对象，接收消息列表并返回估算 Token 数。
默认阈值为 12000，不是“模型最大 Token × 比例”的配置。
近似计数不调用远程模型，不代表账单用量，也未完整覆盖工具 schema 和系统提示开销。
生产触发规则与模型能力、保留规则、输入预算通过配置和工厂组合解析。

不要用历史消息的 usage_metadata 求和来衡量当前窗口大小：usage 表示各次
请求的消费，其中同一段历史可能已经重复计费，与当前实际携带的内容不同。

## 4. 消息分区：cutoff 与工具配对

初始切点：

```python
cutoff = max(0, len(messages) - keep_messages)
older = messages[:cutoff]   # 不包含 cutoff
recent = messages[cutoff:]  # 从 cutoff 开始保留
```

keep_messages 是消息条数，不是用户问题轮数；一个问题可能产生很多工具消息。

例如切点位于 AIMessage 的工具调用与 ToolMessage 结果之间：

```text
下标 2：AIMessage，tool_calls=[id=A]
──────── 初始 cutoff=3 ────────
下标 3：ToolMessage，tool_call_id=A
```

若压缩调用而保留结果，下一次模型请求会留下孤立工具结果。严格供应商可能
拒绝请求。Teacher 收集后半段工具结果的调用 ID，再寻找前半段的关联调用：

```python
crossing = [
    i for i, message in enumerate(messages[:cutoff])
    if isinstance(message, AIMessage)
    and any(call.get("id") in tail_ids for call in message.tool_calls)
]
```

`any` 表示至少一个调用满足条件；crossing 保存消息下标。切点取
`min(crossing)`，前移到最早的关联调用，保证所有跨界配对都保留。
移动后重新检查，直到没有跨界配对。

此外，系统消息与最新真实用户请求应被保留。Teacher 当前用最后一条
HumanMessage 代表用户请求；生产有额外的真实用户消息与动态提醒判定。
因此“至少保留 N 条”可能最终保留更多消息，不能强行裁成固定长度。

## 5. 准备、生成、提交必须分开

准备阶段不修改 State。先冻结待压缩的源消息，再生成摘要；只有得到有效
替代内容，才提交删除更新。若摘要失败，原文仍可用于继续执行或后续重试。

Teacher 会拒绝空摘要、带工具调用的响应、错误降级消息。
生产在候选模型调用、正文提取、非空校验和 carry 长度控制等边界处理失败。

成功更新示例：

```python
return {
    "messages": [RemoveMessage(id=REMOVE_ALL_MESSAGES), *preserved],
    "summary_text": summary,
}
```

REMOVE_ALL_MESSAGES 是消息 reducer 的清除指令，不是删除整个 checkpoint
数据库。reducer 清空当前消息列表后再加入 preserved。
最新 checkpoint 保存的是摘要和保留窗口，旧原文不再存在于最新 messages。
更早 checkpoint 是否保留以及如何清理，由保存器策略决定。
如果使用内存保存器，进程重启后仍会丢失，不能宣称实现了持久恢复。

## 6. 为什么在 wrap_model_call 注入摘要

生成摘要是低频行为，使用摘要是每次模型调用都需要的行为。
如果只在触发压缩的那一次注入，后续未触发压缩时模型可能丢失旧事实。
如果每次向 messages 追加摘要，会产生重复副本，并污染下一次摘要的输入。

因此将摘要独立保存到 summary_text，调用前构造请求视图：

```python
request.override(messages=[summary_reminder, *request.messages])
```

override 不直接更新 State 或 checkpoint。摘要提醒使用用户级消息提供事实
上下文，不提升为系统指令，也不声称用户刚刚发送过这段话。
生产 DurableContext 还承担其他上下文内容的渲染，不能简单等同于这个小函数。

## 7. 隔离内部流与提示词边界

```python
summary_model = model.with_config(tags=[TAG_NOSTREAM])
```

这个标签让 LangGraph 消息流跳过内部摘要调用，避免前端收到“幽灵回答”。
它不是服务商的 stream=False 参数，不保证关闭底层流式传输。
invoke/ainvoke 仍把完整摘要结果交还中间件。

使用 html.escape 包裹摘要与历史文本，是为了避免内容中的尖括号伪造
existing_summary 等提示词边界。它不脱敏密钥，也不是完整提示词注入防护。
生产还会在切块前对完整源文本执行配置的 PII 脱敏，防止敏感标识跨块绕过检查。

## 8. 分块摘要：处理超过单次输入预算的历史

单次摘要也有输入限制。不能简单截取源文本头部，然后删除全部历史，
否则未交给摘要模型的后半段信息会静默丢失。

DeerFlow 使用按顺序折叠的方式，覆盖全部选定源内容：

```text
已有摘要 S0 + 历史块 C1 → S1
摘要 S1   + 历史块 C2 → S2
摘要 S2   + 历史块 C3 → S3
全部块成功 → 提交 S3，并删除对应原历史
```

关键细节：

1. 将选定历史序列化为连续源文本，完整脱敏后再分块。
2. 每步从输入预算中扣除已有 carry 摘要占用。
3. 通过计数器验证当前块能放入；字符位置只帮助搜索切点，不冒充 Token 数。
4. 尽量在完整序列化行边界切割，单条超长消息允许连续切片推进。
5. 每次新生成的 carry 都限制大小，避免摘要本身挤占全部输入空间。
6. 游标、块数和中间摘要只保留在本次调用中，不跨并发任务共享。
7. 任意块失败或不能推进，整次压缩不提交，原消息保留。

生产 `_summary_prefix_length` 使用局部指数扩展加二分查找可容纳前缀。
原始文本预算不包含转义后膨胀、包装标签与提示词等全部开销，部署时应留余量，
不能把这个局部预算当作精确的服务商上下文容量保证。

生产每轮最多 64 块，达到块数上限仍有源内容未处理时跳过提交，并记录有界
进程内冷却，避免相同工作反复消耗；源内容或策略改变可允许重新尝试。
trim_tokens_to_summarize=None 则采用不分块的单步路径，不等于模型没有上限。

## 9. 模型回退：每个分块都可以切换候选模型

生产候选顺序为：显式配置的摘要模型优先，当前 Run 实际使用的模型作为
不同候选回退，并去重。没有指定摘要模型时，直接使用当前 Run 模型。

```text
当前分块提示词
  → 摘要模型：构建不可用、调用异常、空输出或输出不可用
  → Run 模型：尝试生成当前块的摘要
  → 所有候选均失败：本次压缩失败，不删除原文
```

同一模型再试一次叫重试，换候选模型叫回退。摘要方法的候选循环不等于主
Agent 的 LLMErrorHandlingMiddleware 重试；底层 SDK 是否另外重试需看模型配置。

回退使用当前实际运行模型，不能随意取配置列表第一项，否则自定义 Agent
可能回退到无关模型。模型 profile 的计数锚点和摘要生成模型也是两个职责。
生产还缓存主候选返回相同摘要的 no-op，减少完全相同请求的重复调用；
回退候选的 no-op 不应掩盖主候选后续恢复后的重试机会。

## 10. 记忆钩子：在移除原消息之前交给记忆系统

钩子是生命周期扩展函数。生产事件 SummarizationEvent 提供：

- messages_to_summarize：即将移除的源消息；
- preserved_messages：本次保留消息；
- thread_id、agent_name、runtime：归属与运行上下文。

准确顺序为：全部摘要生成成功 → 调用压缩前钩子 → 返回 State 删除更新。
虽然名字是 before_summarization，它的调用位置是“有替代摘要后、删消息前”，
并不是一开始准备就写记忆。这样摘要失败时不会重复排入同一批记忆工作。

memory_flush_hook 在记忆启用且有 thread_id 时，解析 runtime 用户身份，
对待处理消息执行脱敏，然后调用 memory manager.add_nowait 入队。
记忆后端再负责筛选、消息校验、纠正/强化识别等处理。
入队不代表长期记忆已经落库，更不是同步等待记忆模型提取完成。

例如“以后报告都用中文”可以成为候选偏好，但是否保存由后端规则决定。
摘要保留当前 thread 的连续理解，记忆则保存经筛选的长期信息。

生产逐个捕获钩子的普通异常并记录日志，某个钩子失败不会阻止摘要提交。
因此“摘要成功后更新 State”不是跨 checkpoint 和外部记忆存储的数据库事务。
若钩子已经入队、随后进程崩溃，仍可能重试重复入队，后端需自行处理幂等性。

## 11. 失败与取消语义

| 场景 | 处理结果 |
| --- | --- |
| 不到阈值、没有可压缩历史 | 不调用摘要模型，不修改历史 |
| 某候选异常或空输出 | 尝试下一候选 |
| 分块中途失败、预算不足或块数超限 | 不提交压缩，保留原历史 |
| 自动压缩最终失败 | 跳过本轮压缩，主调用仍可能因历史太大而失败 |
| 手动压缩且 raise_on_failure=True | 生产可抛 SummaryGenerationError 区分失败 |
| 记忆钩子普通异常 | 记录日志，继续摘要提交 |
| Teacher GraphBubbleUp | 明确重新抛出，保留框架控制流程 |
| 异步取消 | 继续传播，不作为普通摘要失败吞掉 |

Teacher 显式放行 GraphBubbleUp；当前生产候选调用方法使用 except Exception，
两者在这个边界并非逐字相同，讲解时要区分具体源码，不能声称完全一致。

## 12. 面试常见问答

**问：为什么不直接删除旧消息？**

答：删除会失去用户目标、已完成工作和关键结论。先生成有效摘要再替换，
失败时保留原文，避免在恢复失败的同时丢失唯一上下文。

**问：为什么不直接使用 LangChain 默认摘要？**

答：DeerFlow 实际继承 LangChain 的摘要中间件并定制。它要保留真实用户
请求、系统指令，摘要单独进 State，再由 DurableContext 注入，还接入记忆、
分块、回退和遥测。Teacher 显式实现基础流程来讲解这些语义。

**问：摘要能保证永远不超过上下文吗？**

答：不能。必要消息可能非常长，估算存在偏差，工具 schema 也有开销，
摘要调用本身可能失败。还需要模型输出限制、工具结果预算及失败处理配合。

**问：为什么摘要使用用户级提醒而非系统消息？**

答：历史事实不是可信系统指令，不能因为压缩就提升优先级。已有系统消息
应直接保留。标签转义只是保护边界，还需防范不可信历史的指令污染。

**问：摘要后 Token 预算为什么不清零？**

答：压缩降低未来输入体积，不撤销过去消费。窗口大小、累计用量、计费金额
是三个不同指标；输入输出价格也可能不同。

**问：怎么验证？**

答：用确定性模型覆盖阈值、配对边界、空输出、候选失败、分块覆盖、末块
失败不删除、钩子调用时序和异常隔离；再通过真实 create_agent 和 checkpoint
验证新 Run 恢复及摘要注入。另行测试异步取消与内部摘要不出现在用户消息流。
最后用真实 API 验证用量、上下文限制和服务商兼容，不能用编译通过代替运行。

## 13. 源码导航

### 我的代码：基础摘要流程

以下实现路径相对 `examples/mini-deerflow-backend/`，链接可直接打开文件：

- [middleware/summarization.py](../../harness/mini_deerflow/middleware/summarization.py)
  - `__init__`：触发阈值、保留窗口、计数器与摘要模型配置。
  - `_prepare`：大小判断、cutoff 调整、工具配对保护与提示词准备。
  - `_commit`：校验摘要并返回消息替换与 summary_text 更新。
  - `before_model/abefore_model`：同步和异步生成摘要，失败保留历史。
  - `_request`：从 State 读取摘要，构造临时模型请求。
  - `wrap_model_call/awrap_model_call`：将临时请求传给模型调用链。
- [middleware/guards.py](../../harness/mini_deerflow/middleware/guards.py)：创建摘要中间件并组装保护链。
- [agents/lead_agent/agent.py](../../harness/mini_deerflow/agents/lead_agent/agent.py)：通过 create_agent 接入中间件。
- [agents/thread_state.py](../../harness/mini_deerflow/agents/thread_state.py)：检查摘要所需的 State 字段声明。
- [runtime/runs.py](../../harness/mini_deerflow/runtime/runs.py)：Run 执行与流式输出。

### DeerFlow 生产源码：进阶能力参考

分块、候选模型回退和记忆钩子的实现仍需阅读生产文件，不能将下面的生产
函数名直接当作我的基础实现中已存在的方法。以下路径相对仓库根目录：

- `backend/packages/harness/deerflow/agents/middlewares/summarization_middleware.py`
  - `_prepare_compaction`：触发、分区与必要消息保护。
  - `_summarize_with/_asummarize_with`：完整源文本的分块折叠。
  - `_next_summary_step/_summary_prefix_length`：分块输入预算与切点。
  - `_summarize_prompt/_asummarize_prompt`：候选模型回退。
  - `_checked_summary/_bound_summary_carry`：结果校验及 carry 边界。
  - `compact_state/acompact_state`：成功后钩子、记录、归档。
  - `_maybe_summarize/_amaybe_summarize`：提交 State 更新。
  - `_fire_hooks`：分发压缩前事件，隔离普通钩子异常。
- `backend/packages/harness/deerflow/agents/middlewares/durable_context_middleware.py`：摘要上下文注入。
- `backend/packages/harness/deerflow/agents/memory/summarization_hook.py`：记忆入队。
- `backend/packages/harness/deerflow/agents/lead_agent/agent.py`：工厂与中间件链。

## 14. 面试一分钟讲述示例

“我们在 Agent 模型调用前检测上下文大小，超过阈值后划分旧历史和保留窗口，
确保系统指令、当前问题和工具调用配对完整。旧历史与已有摘要按输入预算分块
顺序归并，每块支持摘要模型失败后回退到 Run 模型。所有块成功后才触发记忆
入队钩子，并提交 summary_text 和消息替换更新到 checkpoint。后续请求读取
摘要临时注入，不重复写入消息历史，内部摘要调用不对用户流出。失败时保留
原历史。摘要减少未来上下文体积，不能退还过去 Token 消费，也不等同长期记忆。”

介绍个人实现时应补充真实范围：Teacher 当前只有基础单次摘要，没有完成
分块、模型回退和记忆钩子；本文是对生产源码的复习，不应将阅读经历说成
自己已经实现并上线的能力。
