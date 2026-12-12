# 第八阶段第一课：RunStore 参考实现

本文记录第一课的内存 RunStore 范围，覆盖创建、查询、成功、失败、取消和关闭。后续扩展已实现 [SQLite/PostgreSQL 统一存储](stage-08-database-backends.md)；阅读本课时应区分基础接口与后续数据库能力。

## 一、先理解模块设计

### 1. 为什么要从 RunManager 抽出存储

原来 RunManager 同时拥有 `_runs` 字典和 `_tasks` 字典。前者是执行记录，后者是活跃协程，两者生命周期不同。
接入数据库时，如果在创建、更新、取消等每一处字典操作旁边插 SQL，Manager 将同时承担调度与存储，还容易漏掉异常路径。

因此先把元数据读写集中到 RunStore，Manager 仍决定何时开始、完成或取消。这一步不改变 Agent、SSE 协议和现有状态名称。

| 模块 | 保存/处理什么 | 由谁管理 |
| --- | --- | --- |
| RunSnapshot | run_id、thread_id、user_id、状态、时间、错误 | 数据契约，与具体存储无关 |
| RunStore | Run 元数据读写 | Gateway 创建并注入 |
| RunManager | 活跃 Task、取消、流清理与执行顺序 | Gateway 创建并排空 |
| StreamBridge | 实时事件日志与订阅 | Gateway 创建并关闭 |
| checkpointer | 图状态与会话恢复 | Agent 调用链使用 |

不要把 Task 放进 Store，也不把 Store 当作 checkpoint 或事件存储。

### 2. 分为接口、实现与组装

`RunStore` 定义行为；`MemoryRunStore` 实现进程内存储；Gateway 决定使用哪个实现，注入 RunManager。
Manager 只依赖接口，不通过 isinstance 分支判断数据库类型，不再访问存储内部的字典。

接口采用 async 方法，便于未来实现异步数据库调用。async 不是“自动在线程运行”，内存操作无需额外创建线程；阻塞 SQL 将来必须使用合适驱动或移出事件循环。

### 3. 为什么拆出 run_schemas.py

Manager 与 Store 都依赖 RunSnapshot、RunStatus。如果类型仍定义在 runs.py，Store 为了导入类型会反向导入 Manager，容易形成循环导入。
独立数据模块形成单向依赖：Manager → Store → schemas，同时 Manager 也直接使用 schemas。
原来的 `mini_deerflow.runtime` 和 `runtime.runs` 导入路径仍能取得这些类型，现有路由不需要改成新的私有路径。

## 二、生产对照与本课简化

已核对以下源码，路径相对仓库根目录：

- `backend/packages/harness/deerflow/runtime/runs/store/base.py`：RunStore 的 put/get/update_status 等异步接口。
- `backend/packages/harness/deerflow/runtime/runs/store/memory.py`：内存实现与记录副本语义。
- `backend/packages/harness/deerflow/runtime/runs/manager.py`：运行管理与存储协作。
- `backend/packages/harness/deerflow/runtime/runs/schemas.py`：运行数据契约。

Teacher 保留现有 `runtime/runs.py` 文件，存储放在相邻的 `runtime/run_store/`；没有为了目录完全一致而搬迁所有旧入口。
生产基础接口支持许多字段、筛选、分页、租约和幂等能力。本课只实现当前 Manager 使用的三个操作：

| 方法 | 本课契约 |
| --- | --- |
| put(snapshot) | 保存记录的独立副本；同 ID 可覆盖，不等于请求幂等创建 |
| get(run_id, user_id=None) | 返回独立副本；不存在或用户筛选不符返回 None |
| update_status(run_id, status, error=None) | 原子更新状态、错误与更新时间；不存在返回 False |

生产 put 接收展开字段并使用字典记录，本课继续使用已有 RunSnapshot，减少教学中无关的数据转换。
生产 update_status 可以用 False 明确表示没有更新；Manager 对这个结果抛 RunNotFoundError，不静默把缺失记录视为成功。
user_id=None 沿用生产基础存储接口的“不筛选”语义，当前 HTTP 查询仍未接完整身份认证，不能因此宣称已完成多租户授权。

本课额外定义 aclose 作为显式资源所有权契约；它不是生产基础接口方法的逐字复制。内存 Store 没有连接，默认关闭为空操作，不删除记录、不假装关闭数据库。

## 三、实际调用流程

### 创建与执行

```text
lifespan
  → MemoryRunStore() 保存到 app.state.run_store
  → RunManager(..., store=app.state.run_store)

create_run
  → 生成 queued 快照
  → 在任务注册锁内检查服务未关闭
  → await store.put(snapshot)
  → 登记成功后才 create_task
  → 返回创建快照

_execute
  → await store.update_status(..., running)
  → 读取记录，取得 thread/user 信息
  → 执行 Agent 并发布消息
  → 成功写 completed；异常写 failed；取消写 cancelled
  → 原有 Sandbox 引用与事件流收尾
```

“先登记后启动”保证后台执行与查询能找到记录，但不是数据库写入与 Task 创建之间的分布式事务。
将来换数据库后，如果写入成功但进程在创建 Task 前崩溃，可能留下 queued 记录，需要专门恢复策略，不能靠这个顺序自动续跑。

### 查询

Manager 调用 Store.get；得到 None 时抛业务异常，再由现有路由映射成 404。
Store 不知道 FastAPI，Manager 不读取 `_store._runs`，HTTP 层也不直接访问数据库。

### 取消与关闭

协程启动前取消时，执行函数内部的 except/finally 可能完全不运行。cancel_run 原有补齐逻辑仍调用 `_update`，现在也会写入 Store。
执行中取消由 `_execute` 记录 cancelled。关闭流程先排空 Manager，再关共享 Store，然后继续关闭 Provider 与事件桥。

```text
Gateway 注入 Store：Gateway 创建 → Manager 使用 → Manager 排空 → Gateway 关闭
独立脚本未注入：Manager 创建默认 MemoryRunStore → 排空 → Manager 自己关闭
```

不能让 Manager 自动关闭外部注入的共享 Store，否则其他使用者可能还在读写。

## 四、实现重点

### 1. 两把锁保护不同事务范围

Manager 的 asyncio.Lock 保护“检查关闭 → 登记 Run → 保存 Task”等调度操作；Store 的 asyncio.Lock 保护记录读写的一致性。
aclose 也先拿 Manager 锁设置关闭标记并取得任务列表，再在锁外取消和等待。
这样慢 put 尚未完成时，关闭会等待登记完成；登记完成后出现的 Task 也会被排空，不会遗漏到已关闭的服务后面。
Store 不回调 Manager，因此没有相反方向拿锁。内存操作持锁期间不等待模型、网络或其他外部 I/O。
两把锁均不解决多进程竞争，未来数据库实现必须提供自己实际能保证的原子性。

### 2. 读写都隔离对象引用

put 时复制，避免调用者随后改坏已存记录；get 时复制，避免查询者绕过 update_status 修改内部状态。
当前 RunSnapshot 字段没有嵌套可变对象，用 dataclasses.replace 足够。新增可变字典或列表字段后必须重新审视深拷贝要求。

### 3. 原子更新不等于合法状态机

Store 保证 status、error、updated_at 一起修改，但不在本课实现所有状态转换限制。
Manager 仍负责正常生命周期顺序与已有取消补齐。生产的终态条件更新、跨进程取消胜出和租约接管不能由普通 update_status 冒充。

### 4. await 的含义

await put/update_status 表示等待存储操作返回，下一步才继续。内存实现一般立即完成，不需要 to_thread 包装字典操作。
未来有 I/O 的实现必须明确写入确认、取消与失败结果。当前只验证登记失败不会启动任务，没有承诺数据库断连、提交结果未知时的完整重试恢复策略。

## 五、建议阅读顺序

路径相对 Teacher：

1. `harness/mini_deerflow/runtime/run_schemas.py`：先看保存的数据。
2. `harness/mini_deerflow/runtime/run_store/base.py`：看调用方与实现方约定。
3. `harness/mini_deerflow/runtime/run_store/memory.py`：看锁、复制、状态更新。
4. `harness/mini_deerflow/runtime/runs.py`：追 create_run/get_run/_update/cancel_run/aclose。
5. `app/gateway/app.py`：看 Store 创建、注入、排空后关闭。
6. `tests/test_run_store.py`：通过假 Agent 观察生命周期，无需真实模型凭据。

## 六、本课作业与验收

参考实现已覆盖以下范围，作业只需完成同等能力，不强制编写测试类：

- Run 元数据移交 Store，Manager 不保留另一份 `_runs` 作为第二数据源。
- 创建、查询、成功、失败、排队前取消、运行中取消和关闭均经 Store。
- Store 返回副本，get 缺失与 update_status 缺失有明确契约。
- Gateway 显式注入共享 Store；独立调用保留默认内存实现。
- Manager 先排空，再关闭由相应拥有者创建的存储。
- SSE、checkpoint、Sandbox、旧公开导入路径不因抽取存储而改变。

验证需要区分：代码检查、离线假 Agent 执行、HTTP 联调和真实模型联调。本课没有 SQLite，因此没有“重启后仍能查询”的验收，也不能宣布第八阶段全部完成。

## 七、面试追问

**为什么先写内存 Store？** 先验证职责迁移与行为等价，后续替换数据库时才能区分是调度回归还是存储实现问题。

**为什么不把原字典公开给路由？** 会让查询者绕过更新契约；换数据库后也无法继续用相同方式访问。

**加了 RunStore 是否可以重启恢复？** 不可以。当前还是内存，且活跃 Task 与元数据是两类对象；落库、遗留状态处理和恢复执行都需要后续设计。

**本课和生产完全相同吗？** 对齐的是存储与调度分离、基础异步读写及副本语义；记录表示、接口范围、关闭契约和生产租约/幂等能力存在明确差异。
