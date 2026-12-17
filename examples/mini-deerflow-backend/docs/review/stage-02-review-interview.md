# 阶段 02：create_agent 与状态设计——设计、重点与面试

本文作业源码路径相对 `examples/mini-deerflow-backend`。学习清单中的 `explicit-state-graph` 是历史阶段名称；本阶段实际方案是 LangChain create_agent，不手写 StateGraph 替代。

## 一、模块如何设计

### 1. 为什么从手写循环转向框架

第一阶段让我们看清了模型、工具和消息之间的往返。继续扩展时，如果自己维护通用节点、工具路由和状态合并，就会重复实现框架能力，并给后续中间件增加接入成本。

因此保留一个 Agent 工厂，使用 create_agent 组装通用执行流程，将自定义部分集中在 State、Context、工具和中间件。

### 2. 工厂通过依赖注入组装

调用方提供模型、工具、可选 checkpointer，工厂声明系统提示、state_schema、context_schema 和 middleware。
工厂不在内部偷偷创建另一个模型或存储实例，便于 Gateway 管理共享生命周期，也便于测试时替换依赖。

```text
调用方创建依赖
  → make_lead_agent(model, tools, checkpointer, ...)
  → create_agent(...)
  → 获得可 invoke/ainvoke/astream 的图
```

### 3. 状态与上下文为什么分开

| 类别 | 用途 | 当前例子 |
| --- | --- | --- |
| State | 节点更新、按 reducer 合并，可随 checkpoint 保存 | messages、summary_text、thread_data |
| Context | 当前调用的环境与执行信息 | user_id、thread_id、本次临时统计或资源标记 |
| 调用 config | 框架运行参数 | configurable.thread_id |

同名 thread_id 出现在 context 与 config 中是承担不同职责，不是两处都保存了对话历史。Context 不是“业务对象绝对不可变”的保证；当前实现会在字典中保存本次 Run 的内部信息。

## 二、完整调用流程

```text
调用 invoke，输入新增 messages
  → 框架将输入合并到 State
  → 执行模型及相关中间件
  → AIMessage 无工具调用：结束
    AIMessage 有工具调用：工具节点执行并产生 ToolMessage
  → 更新 State，再进入模型
  → 返回最终 State
```

create_agent 返回的是可执行图，不是某一轮最终回答。调用后的结果通常包含 messages，调用方应读取目标消息，不能假设返回值就是字符串。

## 三、实现重点

### AgentState 与自定义字段

ThreadState 继承 AgentState，沿用框架对 messages 的定义与 reducer。只增加业务确实需要的字段，不重复维护另一份消息列表。
当前 summary_text、thread_data、sandbox 等是后续阶段增量，第二阶段本身重点是状态契约。

### reducer 决定怎么合并，不是装饰信息

默认覆盖字段接到新值时替换旧值；使用 operator.add 的字段会按加法合并。
例如累加计数旧值 2、更新值 1，得到 3；若错误地每次返回累计总值 3，就可能被再次累加成 5。
model_calls 字段的声明展示合并规则，本身不会自动统计模型调用，仍需要实际更新逻辑。

消息 reducer 也不是简单 list.extend：它支持按消息 ID 更新及删除等语义。后续摘要删除旧消息依赖的就是这类状态更新契约。

### 中间件扩展与核心循环的边界

before_model、wrap_model_call、wrap_tool_call 等接入点承担不同职责。需要扩展某个调用边界时，通过对应中间件接入，而不是再写一套外层模型工具循环。
本阶段理解接入方式即可，不能把后续重试、预算与摘要说成第二阶段已实现。

### 类型声明不是认证系统

TypedDict 描述字段结构，不能证明传入 user_id 的调用者真的拥有该身份。身份认证和资源归属检查属于另外的边界。

## 四、源码导航与演进

- `harness/mini_deerflow/agents/lead_agent/agent.py`：make_lead_agent、RequestContext、_build_middleware。
- `harness/mini_deerflow/agents/thread_state.py`：ThreadState 与字段 reducer。
- `harness/mini_deerflow/middleware/guards.py`：当前中间件组装，属于后续扩展后的入口。
- [原教学讲义](../../../mini-deerflow-teacher/docs/teaching/stage-02-agent-state.md)：第二阶段原讲义。
- DeerFlow 对照：`backend/packages/harness/deerflow/agents/lead_agent/agent.py`、`agents/thread_state.py`，遵循 Agent 工厂与业务状态扩展的分层。

## 五、面试表达与追问

**为什么不用手写图？** 当前通用 Agent 循环可以由 create_agent 表达，定制主要落在状态和中间件，复用框架契约可减少重复代码。

**State 和 Context 怎么选？** 需要作为图状态演进并恢复的内容放 State；本次身份及临时执行信息放 Context；框架参数通过 config 传递。

**定义 reducer 会自动触发更新吗？** 不会。Reducer 只规定收到更新后如何合并，不负责产生更新。

**共享一个 Agent 图是否等于共享所有人的消息？** 不等于。跨调用恢复由 checkpointer 和 thread 配置决定；可变的共享实例字段仍需避免混入某次执行的私有状态。

**这一阶段的边界？** 解决标准执行图和状态扩展，跨次对话恢复要到第三阶段接入 checkpointer。
