# 第八阶段第一课：先设计 Run 与事件持久化的边界

状态：设计起点。第一课提供 [RunStore 接口与内存实现](stage-08-run-store.md)，后续已补齐 [SQLite/PostgreSQL 统一存储](stage-08-database-backends.md) 与 [会话展示事件持久化](stage-08-conversations.md)。自动执行恢复仍未实现。

## 一、先明确这一阶段解决什么

当前模型能执行工具，客户端能订阅事件，但 Run 元数据、事件桥和 checkpointer 仍使用进程内实现。
服务重启后可能同时丢掉三类数据：某次执行的状态、它的展示/调试记录、下次对话所需的图状态。

它们虽然都与一次 Agent 执行有关，但读取目的和写入时机不同，不应直接混进一张聊天记录表。

| 数据 | 典型问题 | 负责模块 |
| --- | --- | --- |
| Run 元数据 | 某次执行是谁创建的，排队/运行/结束了吗，是否有错误？ | RunStore |
| 运行事件 | 这次执行产生过哪些消息或跟踪记录，如何回看？ | RunEventStore |
| 图状态快照 | 同一 thread 下次如何继续处理消息和其他 State？ | checkpointer |
| 实时传输 | 正在连接的客户端如何等待下一条事件？ | StreamBridge |

本阶段不能把“文件存在”“checkpoint 存在”或“SSE 曾经发送成功”当作 Run 历史已经持久化的证据。

## 二、当前 DeerFlow 对应源码

路径相对仓库根目录：

- `backend/packages/harness/deerflow/runtime/runs/store/base.py`：RunStore 契约。
- `backend/packages/harness/deerflow/runtime/runs/store/memory.py`：内存实现，承接原有字典行为。
- `backend/packages/harness/deerflow/runtime/runs/manager.py`：Run 管理与存储接口协作。
- `backend/packages/harness/deerflow/runtime/events/store/base.py`：统一事件存储契约。
- `backend/packages/harness/deerflow/runtime/events/store/memory.py`、`db.py`、`jsonl.py`：不同事件存储实现。
- `backend/packages/harness/deerflow/runtime/journal.py`：执行记录与存储协作。
- `backend/packages/harness/deerflow/runtime/stream_bridge/`：实时事件传输。
- `backend/packages/harness/deerflow/config/run_events_config.py`、`checkpointer_config.py`：不同能力的配置入口。

生产接口还包含幂等、归属、租约、取消竞争和批处理等能力。教学会按课次缩小范围，但不能宣称第一课就覆盖这些生产语义。

## 三、设计上怎样接入

保持既有分层：Gateway 在 lifespan 创建存储依赖，注入 RunManager；路由仍通过共享 Manager 操作，不直接写数据库。

```text
HTTP 创建/查询/取消
    ↓
RunManager：任务生命周期与业务顺序
    ├─ RunStore：执行元数据
    ├─ RunEventStore：历史事件
    ├─ StreamBridge：实时发布与订阅
    └─ Agent + checkpointer：图运行与会话恢复
```

依赖接口后，内存和数据库实现可以在启动时选择。更换存储不应迫使路由重新管理任务，也不应让模型工具知道数据库表结构。
存储操作若是同步阻塞 I/O，需要移出事件循环；若使用异步数据库驱动，就按其生命周期和取消契约管理连接。

## 四、第一步为什么先抽取 RunStore

现有 RunManager 直接管理 `_runs` 字典。如果直接在每个字典操作旁边插入 SQL，会混合调度与存储职责，还容易遗漏取消、失败和关闭路径。

第一步应先识别真实读写点，定义当前闭环需要的最小接口，提供保持现有行为的内存实现，再替换 Manager 对字典的直接依赖。
之后接入 SQLite 时，验证相同生命周期在不同实现下的一致性，而不是同时重写调度器和数据库。

第一课现已提供 put/get/update_status、内存实现、Manager 接入与关闭契约，详见 RunStore 讲义。不把生产完整接口提前列成作业必须项。

## 五、提前理解两个关键边界

### 记录持久化不等于执行可恢复

重启后能查询一个 running 记录，不代表之前的 asyncio.Task 还存在。
需要单独制定遗留执行处理策略，不能仅根据数据库中的 running 就告诉客户端任务仍在正常推进。
真正续跑还涉及 checkpoint、工具副作用、任务归属和恢复协议，本阶段会单独说明，不以重新创建一个 Task 冒充无损恢复。

### 事件写入失败不能随意重试

生产事件存储区分“确定没有提交”和“提交结果未知”。若数据库已写入，但确认响应丢失，盲目重试可能制造重复事件。
因此后续设计需要明确事件标识、写入确认与幂等语义；不能泛化为捕获任何异常后再插入一次。

实时发送和持久化也不是天然原子操作，需要明确哪一个先成功、失败如何对外体现，不能假设加了数据库就没有事件缺口。

## 六、从哪里开始阅读

先看你作业的 `harness/mini_deerflow/runtime/runs.py`，标出 `_runs` 的所有读写，再看生产 RunStore 的 base 与 memory，理解“调度依赖存储契约”的分层。
此时先回答：数据由谁创建、何时更新、查询从哪里读、关闭谁负责。先不要进入事件表、恢复租约和复杂事务的细节。

这一课的目标是理解模块设计，后续参考实现继续使用 create_agent 和现有 Gateway 生命周期，不更换 Agent 核心循环。
