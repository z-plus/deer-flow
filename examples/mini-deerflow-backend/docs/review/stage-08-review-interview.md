# 第八阶段复习：持久化模块的设计、事务与状态一致性

本文按“整体设计 → 调用流程 → 实现细节 → 竞争修复 → 源码阅读”的顺序复习。
以 `examples/mini-deerflow-backend` 当前代码为准，下文作业路径均相对此目录。生产对照路径相对仓库根目录。

## 一、先理解这一阶段为什么这样设计

### 1. 从需求推导模块

上一阶段已经能运行模型与工具，但服务重启后会丢失内存中的 Run 记录和图状态；前端对话列表又保存在浏览器，换浏览器无法恢复。

这一阶段需要分别回答：

1. 某次问题执行结束了吗，是否失败？
2. 我创建过哪些对话，每段对话叫什么？
3. 之前的问题、回答和工具结果如何回看？
4. 同一段对话下次如何继续模型上下文？
5. 刷新、取消与任务完成同时发生时，用户应看到什么状态？

这些问题的数据用途不同，因此没有设计一张包揽所有内容的“聊天记录表”。

### 2. 总体分层

```text
config.yaml
    ↓ 读取、校验、路径规范化
Gateway lifespan → open_storage
    ├─ SqlRunStore → RunManager：登记与更新执行记录
    ├─ ConversationStore → 对话 API：目录和展示历史
    ├─ DatabaseStreamBridge → SSE：从持久化事件读取增量
    └─ LangGraph Saver → create_agent：图状态保存与恢复
```

Gateway 负责创建和注入依赖，Manager 负责调度，Store 负责数据，路由负责 HTTP，前端负责展示。
数据库访问不散落在模型工具中，也不让前端每收到一个 Token 再把答案回写服务器。

### 3. 状态、资源与传输分开

| 类别 | 例子 | 保存位置 |
| --- | --- | --- |
| 可查询记录 | Run 状态、时间、错误 | RunStore |
| 对话管理信息 | 标题、用户、更新时间 | ConversationStore |
| 展示历史 | 用户输入、回答事件、工具结果、用量 | Turn 与事件表 |
| 模型执行状态 | messages、summary_text 等 State | checkpoint |
| 活跃资源 | asyncio.Task、Session、连接池 | 当前进程，不序列化入库 |

核心原则是：保存执行记录不等于保存执行中的协程。数据库中仍是 running 的旧记录，也不证明重启后存在活跃 Task。

## 二、模块职责与源码导航

| 文件 | 负责什么 | 重点看什么 |
| --- | --- | --- |
| `harness/mini_deerflow/persistence/config.py` | 统一数据库配置 | backend、sqlite_dir、postgres_url |
| `harness/mini_deerflow/config.py` | YAML 缓存与路径解析 | 数据库目录如何跟随工作区 |
| `harness/mini_deerflow/persistence/provider.py` | 创建与关闭存储资源 | open_storage、AsyncExitStack |
| `harness/mini_deerflow/runtime/run_schemas.py` | Run 数据契约 | RunSnapshot、RunStatus |
| `harness/mini_deerflow/runtime/run_store/base.py` | 元数据存储接口 | put/get/update_status/create_run |
| `harness/mini_deerflow/runtime/run_store/memory.py` | 内存实现 | 副本隔离与锁 |
| `../harness/mini_deerflow/runtime/run_store/run_sql.py` | SQL RunStore | 短 Session、原子登记 |
| `harness/mini_deerflow/persistence/conversations.py` | 对话目录、输入和事件 | import_legacy、append_event、detail/history |
| `harness/mini_deerflow/streaming/database.py` | 持久化事件到 SSE 的桥 | publish、subscribe、游标 |
| `harness/mini_deerflow/runtime/runs.py` | 执行生命周期 | create_run、_execute、cancel_run、_finalizing |
| `harness/mini_deerflow/runtime/cancellation.py` | 取消后排空 | await_drained |
| `app/gateway/app.py` | 依赖组装 | 先排空任务、后退出连接 |
| `app/routers/threads.py` | 对话列表与历史 API | live、终态事件、中断判断 |
| `frontend/src/App.vue` | 加载、恢复与展示 | hydrate、consume、旧数据迁移 |

Teacher 的运行适配器在 `app/gateway/agent_runtime.py`；作业在 `harness/mini_deerflow/runtime/agent_runtime.py`。其余核心存储模块保持相同分层。

## 三、数据库后端怎样统一选择

```yaml
database:
  backend: sqlite # memory / sqlite / postgres
  sqlite_dir: null # 默认 sandbox.base_dir/database
  postgres_url: "$DATABASE_URL"
  pool_size: 5
  pool_recycle: 300
  command_timeout: 30.0
```

| backend | RunStore | checkpoint | 对话目录与展示历史 |
| --- | --- | --- | --- |
| memory | MemoryRunStore | InMemorySaver | 数据库对话接口返回 503，不退回浏览器 |
| sqlite | SQLAlchemy + aiosqlite | AsyncSqliteSaver | SQLite 应用表 |
| postgres | SQLAlchemy + asyncpg | AsyncPostgresSaver + psycopg_pool | PostgreSQL 应用表 |

默认 SQLite 文件是 `C:/Users/Lenovo/.mini-deerflow/database/deerflow.db`。
sqlite_dir 省略或为 null 时跟随工作区；显式相对路径以 config.yaml 位置解析。改工作区默认根也会影响默认数据库目录，切换前要处理原有数据。
两类存储在 SQLite 中共用文件，在 PostgreSQL 中共用数据库地址，但连接分别管理。

database 属于启动配置。YAML 缓存发现变化后也不会在线替换现有连接，必须重启；否则旧 Run 可能写一半旧库、一半新库。
连接失败或缺驱动时明确停止启动，不能默默回到内存。PostgreSQL 凭据可通过 $DATABASE_URL 引用环境，不提交真实密码。

## 四、六张表怎样分工

### 1. mini_threads：一段对话的目录

thread_id 是主键，保存 user_id、title、created_at、updated_at。legacy_messages 只保存一次性迁入的旧展示记录，不作为新消息的写入方式。
它支撑侧边栏“一段对话一行”，空对话也可以先创建，不必等第一次模型调用。

### 2. mini_runs：一次执行的元数据

run_id 是主键，通过 thread_id 关联对话，保存用户、状态、时间和错误。一个 thread 可以有多个 Run。
queued/running/completed/failed/cancelled 描述业务执行状态，不是协程对象的序列化。

### 3. mini_turns：本轮用户输入

run_id 是主键，保存 thread_id、content 与 event_seq。正常创建路径中，一轮输入对应一个 Run。
event_seq 是本轮事件的数据库序号分配器，不是消息 Token 计数。

### 4. mini_run_events：展示过程与重放日志

以 `(run_id, seq)` 为组合主键，保存 event 和 JSON data。记录 message、tool、status、end 等已有 SSE 业务事件。
完成状态事件中包含最终回答、Token 用量和保护结束原因等，前端可据此恢复展示与统计。

### 5. checkpoints：LangGraph 图状态快照

由 Saver 管理，包含 thread_id、checkpoint_ns、checkpoint_id、parent_checkpoint_id，以及序列化的 checkpoint 和 metadata 等。
一个 thread 有多份快照。它用于模型继续执行，不是侧边栏的目录表。

### 6. writes：LangGraph 中间写入

记录特定 checkpoint 下任务对 channel 的中间写入，包含 task_id、idx、type、value 等。
task_id 是图任务标识，不是保存活着的 Python asyncio.Task。

```text
Thread
  ├─ 多个 Run
  │    ├─ 本轮用户输入 Turn
  │    └─ 多条 Event
  └─ 多份 checkpoint，以及框架中间 writes
```

这是逻辑关系，不表示所有字段都已定义数据库外键。前端回看完整历史与模型读取压缩后的上下文是两条不同路径，摘要不会自动删除展示事件。

## 五、从启动到关闭的具体流程

### 1. 服务启动

```text
load_config → 规范化 database/sandbox 路径
  → async with open_storage
  → 创建 Engine，登记关闭回调
  → 导入 ORM 模型、create_all 初始化应用表
  → 创建并 setup checkpoint Saver
  → 创建 Session 工厂、RunStore、ConversationStore
  → 注入 Agent、DatabaseStreamBridge、RunManager
  → lifespan yield，开始接受请求
```

应用表与 checkpoint 表分别初始化。先导入模型再 create_all，否则尚未注册到 metadata 的表不会创建。
create_all 不会自动修改旧表列结构。本次新增的是独立表，没有借机宣称已移植生产数据库迁移系统。

### 2. 创建对话和发送问题

```text
POST /api/threads → 创建对话目录
POST /api/threads/{id}/runs
  → Manager 生成 queued 快照
  → Store 在同一事务内核对/创建 Thread
  → 更新标题、保存 Run、保存 Turn 用户原文
  → 提交成功后创建 asyncio.Task
  → 返回 202，后台开始执行
```

SQL 的 create_run 与基础 put 不同：put 只保存 Run 记录，create_run 负责当前业务完整登记。内存接口提供退回 put 的基础实现，数据库实现覆盖它。

### 3. 执行与事件保存

Manager 更新 running，调用 Agent.astream，转换消息与工具结果，通过 Bridge 发布事件。
数据库桥先等待事件提交，然后订阅者才能读到。即使网页没有打开、SSE 尚未连接，后台仍持续保存事件。
LangGraph 同时通过自己的 Saver 保存 checkpoint；它不经过 ConversationStore。

### 4. 页面刷新

```text
GET /api/threads → 列表
GET /api/threads/{id} → 用户消息、状态与已保存事件
  → hydrate 按顺序调用 consume 重建正文、工具和用量
  → 若仍活跃且未结束，携带 Last-Event-ID 继续订阅
```

新数据不再写入 localStorage。当前选择、未发送草稿和连接状态仍是页面内存中的临时交互状态，不是另一套持久化事实来源。

### 5. 关闭

先取消并排空 Manager，让终态、事件和 checkpoint 收尾；再退出存储上下文，释放 Saver 连接/池与 ORM Engine。
AsyncExitStack 让启动中途失败也能退出已经取得的资源；await_drained 保护关键关闭不被外层取消遗留在后台。

## 六、四个必须理解的设计问题

### 1. Engine 与 Session 为什么生命周期不同

Engine 管理共享连接资源，随服务创建和释放；Session 承载一次或一组短数据库操作，使用后及时退出。
每次请求创建 Engine 会反复建立资源；Session 跟着模型运行几分钟，则可能让事务与连接长期占用。同一 AsyncSession 也不应由多个并发任务共享。

### 2. 为什么 Thread、Run 与用户输入一起登记

它们共同描述“谁在什么对话里问了什么”。分开提交可能出现有 Run 却没有原问题，或目录已经更新但执行登记失败。
同一事务保证这些修改一起成功或回滚。已有 Thread 会复用；单独创建空对话仍是合法操作。

### 3. 为什么必须先提交再启动 Task

后台任务会立即查询身份、更新 running、保存事件，需要记录已经存在。登记失败就不能启动工具，避免外部副作用发生后没有对应执行记录。
但是“提交 → create_task”之间仍可能崩溃并留下 queued。它不是数据库与事件循环的原子事务，自动任务恢复尚未实现。

### 4. 同一数据库为什么不是同一事务

ORM Session 与 LangGraph Saver 使用不同连接、各自提交。因此可能 checkpoint 已保存而 Run 完成状态写入失败。
事务边界由具体连接和上下文决定，不由文件名是否相同决定。WAL 也不会把多个连接的事务自动合成一个事务。

## 七、关键实现细节

### 短事务与返回对象

`async with sessions.begin()` 正常退出提交，异常退出回滚。get 使用短 Session，返回普通 RunSnapshot，不将 ORM 对象与已退出的 Session 暴露给路由。
内存 Store 在保存和读取时都复制记录，防止调用者绕过更新方法修改内部数据；当前标量字段可使用 replace，新增嵌套可变字段后要复查复制深度。
SQLite 时间读回可能没有 tzinfo，转换成 UTC aware 时间以保持后端契约一致。

### 原子分配事件序号

append_event 在事务内执行 `UPDATE mini_turns SET event_seq=event_seq+1 ... RETURNING event_seq`，再插入对应事件。
不能在进程内先查 max(seq) 再加一，否则并发写入可能使用相同序号。序号递增与事件插入一起提交，失败一起回滚。

### 游标与持久化重放

事件 ID 为 db-N。Last-Event-ID 表示最后收到的一条，恢复从下一条读取。每个订阅者独立游标，不会瓜分一个消费队列。
DatabaseStreamBridge 通过异步短轮询等待新提交，空闲时发送心跳；end 转为结束哨兵。数据库日志不使用旧内存窗口的延迟淘汰。

### SQLite 与 PostgreSQL 的并发差异

SQLite 连接启用 WAL、busy timeout。复合登记使用 BEGIN IMMEDIATE 提前取得写事务，PostgreSQL 对对应 Thread 使用行锁。
WAL 不会取消 SQLite 单写者限制；行锁与事务也不能替代跨进程执行租约。
PostgreSQL ORM 使用 asyncpg，checkpoint 使用 psycopg 池；Windows 的 psycopg 异步连接要求 Selector 循环，CLI 在建循环前设置。

### 旧浏览器记录迁移

首次读取旧键并事务导入，HTTP 确认后才删浏览器旧键；失败保留，且不阻止数据库中的正常会话读取。
重复导入不覆盖已迁入内容，相同 run_id 的已有轮次不重复展示。
迁移是展示历史迁移，不重跑工具，不伪造已经丢失的完整 checkpoint。

## 八、两个竞争问题及修复思想

### 问题一：completed 被取消请求覆盖

原来可能出现：写 completed → 等待发布完成事件 → 用户取消 → CancelledError 分支写 cancelled。
业务已完成，却因传输收尾被打断而改写终态。

修复步骤：

1. 模型流结束后，在第一次 await 前设置 `_finalizing`，确定进入完成收尾。
2. 完成状态和完成事件通过 await_drained 等待，取消接口只等待这一阶段，不再抢占。
3. 异常与取消分支只把 queued/running 转成失败或取消，不覆盖现有终态。
4. 取消信号仍先直接发给可取消的任务，再保护取消收尾，避免额外调度让尚未开始的 Agent 提前产生副作用。
5. 取消请求自身断开也要等 cancelled/END 补写完，不把请求断开传染给关键清理。

这里的“完成阶段优先”是当前进程内执行规则，不是数据库事务或分布式取消协议。

### 问题二：刷新把成功回答显示成中断

原来查询先读到 running，接着读事件时任务已经完成；接口看到 Task 不再活跃，就误标 interrupted。前端恢复 completed 后又被旧 running 快照覆盖。

修复步骤：

1. 经 Manager 的登记锁确认活动性，避免在数据库刚提交、Task 尚未登记时误判。
2. 确认任务结束后，补读最新元数据和完整事件，取得最后提交的证据。
3. 已有 completed/failed/cancelled 事件时，采用其终态，不用早先快照覆盖。
4. 前端 hydrate 同样保护终态事件，不让旧 interrupted 标记再次盖掉它。
5. 无终态且确实没有生产者时才显示中断，保留已有部分内容，不冒充自动续跑。

测试用 asyncio.Event 固定“读状态 → 暂停 → 完成执行 → 再读事件”的顺序，而不是随机等待，希望碰巧触发竞争。

## 九、与 DeerFlow 的对应关系和当前边界

生产源码入口：

- `backend/packages/harness/deerflow/config/database_config.py`：统一数据库配置。
- `backend/packages/harness/deerflow/persistence/engine.py`：引擎与连接配置。
- `backend/packages/harness/deerflow/runtime/runs/store/`、`persistence/run/`：RunStore 与 SQL 实现。
- `backend/packages/harness/deerflow/runtime/checkpointer/async_provider.py`：异步 Saver 生命周期。
- `backend/packages/harness/deerflow/persistence/thread_meta/`：对话目录。
- `backend/packages/harness/deerflow/runtime/events/store/`、`runtime/journal.py`：持久化事件与生产记录体系。

本阶段对齐分层与生命周期，没有导入生产代码，也没有完整复制生产表结构、callback 事件分类、批处理、Alembic、多 worker 租约或跨进程取消规则。
当前持久化的是数据；服务重启不会自动恢复活跃 Task。从 SQLite 改成 PostgreSQL 也不会自动搬迁数据。
user_id 参数与存储筛选不是完整认证授权系统。数据模型中保存用户归属，不代表客户端有权任意指定用户身份。

## 十、面试复述与自查

可以这样概括：

> 我将运行调度和数据存储分离，用统一配置选择内存、SQLite 或 PostgreSQL。Gateway 创建并注入 RunStore、对话存储和 LangGraph Saver，任务登记在事务提交后才启动。展示事件由服务器直接持久化，前端按游标重建与续传。完成和取消通过明确收尾边界协调，历史恢复优先采用已提交终态证据，同时保留任务恢复、跨库迁移和分布式租约的能力边界。

复习时逐项检查能否解释：

- Thread、Run、Turn、Event、checkpoint 分别解决什么问题？
- 为什么 Store 是接口，SQL 实现只使用短 Session？
- 事务覆盖哪些修改，不覆盖哪些进程内操作？
- 为什么先登记后执行仍不能保证崩溃后一定启动？
- 为什么提交完成状态后仍需要等待完成事件？
- asyncio.Task 的取消与 Run 的业务终态有什么区别？
- 刷新时为什么不能只看最早读取的 running？
- 为什么数据库保存对话不代表完整历史都需要塞回模型上下文？

验证应区分源码检查、编译、假模型图、真实 SQLite/HTTP、前端恢复逻辑、浏览器实测和 PostgreSQL 服务联调。
当前已覆盖 SQLite 重开、Gateway 重启恢复、HTTP 对话与重放、迁移去重、上述竞争复现及前端恢复检查；PostgreSQL 实机测试没有专用库时明确跳过，不能表述为联调通过。

分课细节：[RunStore 第一课](../../../mini-deerflow-teacher/docs/teaching/stage-08-run-store.md)、[统一数据库后端](../teaching/stage-08-database-backends.md)、[数据库对话与事件](../teaching/stage-08-conversations.md)。
