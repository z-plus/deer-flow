# 数据库对话目录、消息历史与事件重放

## 一、模块设计

前端原先用 localStorage 保存整个 conversations 数组，导致同一浏览器之外无法恢复列表，也让“客户端是否收到事件”影响历史是否完整。
现在服务端为事实来源：Thread 保存目录信息，Run 保存执行状态，Turn 保存用户输入，事件表保存展示过程；checkpoint 仍独立保存 Agent 图状态。

| 表 | 保存内容 |
| --- | --- |
| mini_threads | thread_id、用户、标题、创建/更新时间、旧记录迁移数据 |
| mini_runs | 每次 Run 的状态与错误等元数据 |
| mini_turns | 本轮用户原文、run_id/thread_id、事件序号 |
| mini_run_events | 按 Run 递增的序号、事件类型、JSON 数据 |
| LangGraph checkpoint 表 | 模型执行所需的 State，不替代展示历史 |

新输入、Run 元数据和会话更新在一个事务内登记，提交后才启动 Task。首次问题生成标题。数据库冲突时核对用户归属，不覆盖其他用户的 Thread。
每个输出事件先提交数据库，再供 SSE 读取，因此没有打开网页或中途断开，也不影响服务端保存回答。

## 二、生产对照与实现范围

对应 DeerFlow 的 `persistence/thread_meta/{model,sql}.py`、`runtime/events/store/`、`runtime/journal.py` 与流路由分层。
当前教学实现保存既有 SSE 事件，包含正文、推理、工具、完成状态与用量；不是逐字复制生产 callback RunJournal 的事件分类与批处理协议。
实现仍是现有单进程教学服务，不因新增表而获得完整多租户认证、分布式执行所有权或自动续跑能力。

## 三、请求与恢复流程

```text
页面启动 → GET /api/threads → 服务端对话列表
选择对话 → GET /api/threads/{id} → 用户消息 + 回答事件
  → 前端按事件顺序重建正文、工具卡片与 Token 汇总
  → 若仍在运行，从已恢复的游标继续订阅

发送问题 → POST /api/threads/{id}/runs
  → 一个事务登记 Run、Turn、Thread 更新
  → 后台执行 → 逐事件事务写 mini_run_events
  → DatabaseStreamBridge 按游标读事件 → SSE
```

对话历史不是当前压缩后的上下文：即使 checkpoint 中旧消息被摘要替换，展示事件仍可回看。
Run 终态、完成回答与工具证据来自服务端，不接收浏览器逐 token 回写的回答快照。

## 四、接口

| 方法与地址 | 用途 |
| --- | --- |
| GET /api/threads | 列表，按更新时间排序 |
| POST /api/threads | 创建空对话 |
| GET /api/threads/{id} | 读取消息与已保存事件 |
| POST /api/threads/import | 一次性迁入旧浏览器历史 |
| POST /api/threads/{id}/runs | 发送问题，沿用已有 API |
| POST /api/runs/{id}/stream | 实时订阅及历史重放 |

目录接口支持 user_id，当前前端使用 local-user；它只是现有教学身份，不是登录认证。
database.backend 必须为 sqlite 或 postgres 才能使用数据库对话界面。memory 模式仍可用于运行层测试，但对话目录接口明确返回 503，不偷偷退回浏览器存储。

## 五、事件序号、提交与重放

数据库通过 UPDATE ... RETURNING 原子增加本轮序号，再在同一事务插入事件。避免用进程内 max(seq)+1 造成序号冲突。
事件 ID 为 db-N；Last-Event-ID 表示最后收到的事件，重放从其后开始。不同订阅者有独立游标，不会瓜分消息。
内存实现的延迟日志淘汰不再用于数据库事件，完成后可持续重放。事件保留/归档策略和大历史分页界面尚未引入。
当前实时订阅用异步短轮询等待新提交，并提供心跳；数据库读写会影响流速，没有将每条事件提交包装成生产级批处理吞吐保证。

服务重启后可以回看已保存事件，但不会复活旧 Task。没有活动任务而历史状态仍为 running 的回答在 UI 显示为中断；这是一种明确的展示投影，不把历史记录改写成虚假的执行成功。
旧进程中没有 END 的历史流在读完已有事件后结束，避免无限等待。历史任务不能通过单纯修改数据库状态冒充真实取消。

## 六、浏览器记录迁移

前端不再调用 localStorage.setItem 保存对话。当前选择、输入草稿、连接状态只存在页面内存中，刷新后从服务端选择最近更新的对话。
首次打开会尝试读取旧版本的存储键，调用 import 接口。全部数据事务提交且 HTTP 确认成功后，才删除旧键。
导入失败保留旧数据并显示提示，数据库中的已有对话仍可使用；浏览器禁用存储也不阻止正常读取数据库。
重复导入不会覆盖已经迁入的记录。若旧快照包含数据库已有 run_id，会跳过相同轮次，避免用户输入与回答重复。

迁移保存的是旧 UI 历史，不会重跑工具，也不伪造已经丢失的完整 checkpoint。已在数据库中的 checkpoint 继续使用原来的 thread_id；此前仅在内存中存在且已丢失的执行状态不能从展示快照完整还原。

## 七、代码阅读

- `harness/mini_deerflow/persistence/conversations.py`：目录、用户输入和事件模型，以及导入/查询/追加事务。
- `../harness/mini_deerflow/runtime/run_store/run_sql.py`：create_run 原子登记会话轮次与 Run。
- `harness/mini_deerflow/streaming/database.py`：数据库事件到 SSE 的订阅桥。
- `app/routers/threads.py`：对话接口；路由不直接操作 ORM Session。
- `app/gateway/app.py`：注入 ConversationStore，数据库模式选择 DatabaseStreamBridge。
- 作业 `frontend/src/App.vue`：API 加载、历史事件 hydrate、游标去重、一次性迁移。

这些服务端模块也同步到 Teacher；Vue 调试台仍位于作业项目。
新增的都是独立表，create_all 可以在既有教学数据库创建它们；未修改旧 mini_runs 列，也未移植生产完整迁移系统。

## 八、完成、取消与刷新竞争

模型流结束后，Manager 在第一次 await 前标记完成收尾已经开始，取消接口
只等待该收尾，不再打断它。完成状态与完成事件通过 await_drained 排空；
异常与取消分支只允许把 queued/running 转成失败或取消，不能覆盖既有终态。
取消请求自己的连接断开也要排空取消收尾；但取消信号先直接发出，避免保护
协程新增一次调度机会，让原本还未开始的任务先执行。

历史查询不能把第一次读到的 running 当作最后事实。先经过 Manager 登记锁
判断实际任务活动性；确认结束后补读元数据和完整事件，再以已提交终态事件
校正展示状态。前端 hydrate 同样禁止旧快照或 interrupted 标记覆盖终态事件。
这样刷新恰逢完成时不会把成功回答显示为中断。

这是当前单进程的取消/展示一致性保证，不是跨数据库事务，也没有实现
生产多进程的租约、原子取消请求或事件提交结果未知时的安全重试协议。

## 九、验证边界

离线 HTTP 联调使用真实 SQLite 与假模型，覆盖无订阅者也能保存回答、工具/用量、重启重读、双订阅游标、归属拒绝和重复导入。
前端 Node 检查执行 App 真实恢复逻辑，覆盖重建与去重、迁移确认后清理、迁移失败和浏览器存储不可用；另运行 Vite 构建。
这些不是浏览器人工验收或真实模型服务联调；PostgreSQL 仍需要专用实例验证。
