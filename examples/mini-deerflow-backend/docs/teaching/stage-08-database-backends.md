# 第八阶段：统一配置 RunStore 与 checkpoint 的数据库后端

## 一、模块设计：一个配置，两类存储

本次实现将第一课的内存 RunStore 扩展为可选的 memory、sqlite、postgres，并同时替换 Gateway 原先固定的 InMemorySaver。
统一入口是 config.yaml 的 database 节，而不是让 RunStore 和 checkpoint 分别指定两份互不一致的数据库配置。

```text
config.yaml → AppConfig.database
  → Gateway lifespan → async with open_storage(database)
      ├─ run_store → RunManager
      └─ checkpointer → create_agent
  → 停止并排空 RunManager
  → 退出存储上下文：关闭 checkpoint 连接/池与 ORM 引擎
```

| 后端 | Run 元数据 | 图状态 checkpoint |
| --- | --- | --- |
| memory | MemoryRunStore | InMemorySaver |
| sqlite | SQLAlchemy + aiosqlite，mini_runs 表 | AsyncSqliteSaver，LangGraph 自己维护的表 |
| postgres | SQLAlchemy + asyncpg，mini_runs 表 | AsyncPostgresSaver + psycopg_pool |

SQLite 两类表共用 `{sqlite_dir}/deerflow.db`，各自管理连接；PostgreSQL 共用数据库地址，但 ORM 与 checkpoint 连接池各自独立。RunStore 不保存消息历史，checkpointer 不保存 asyncio.Task。

## 二、生产对照与明确差异

源码路径相对仓库根目录，已核对：

- `backend/packages/harness/deerflow/config/database_config.py`：统一 backend、sqlite_dir、postgres_url 及池配置。
- `backend/packages/harness/deerflow/persistence/engine.py`：SQLAlchemy 异步引擎、SQLite 连接级 WAL 配置。
- `backend/packages/harness/deerflow/persistence/run/sql.py`：短生命周期 Session 实现 RunStore。
- `backend/packages/harness/deerflow/runtime/checkpointer/async_provider.py`：AsyncSqliteSaver、AsyncPostgresSaver、psycopg 连接池。
- `backend/packages/harness/deerflow/config/reload_boundary.py`：数据库等基础设施需要重启。

本项目对齐上述分层与驱动选择，不导入生产 deerflow 包。教学表名使用 mini_runs，记录字段仅覆盖当前 RunSnapshot。
当前只用 create_all 初始化新表，未移植生产 Alembic 迁移、数据库自动创建、自定义 PostgreSQL schema、checkpoint 缓存、租约与多 worker 恢复；不能将此库直接指向 DeerFlow 生产数据库并宣称兼容生产表结构。

## 三、配置怎样写

默认模板使用 SQLite，旧配置没有 database 节时默认 memory，避免无声改变已有部署。
本次已为现有本地配置补入 SQLite 节；修改后需要重启。

```yaml
database:
  backend: sqlite
  sqlite_dir: null # 默认 sandbox.base_dir/database
  postgres_url: "$DATABASE_URL"
  pool_size: 5
  pool_recycle: 300
  command_timeout: 30.0
```

sqlite_dir 省略或为 null 时使用 sandbox.base_dir/database，通常为 `C:/Users/Lenovo/.mini-deerflow/database/deerflow.db`。显式指定相对目录时以 config.yaml 所在目录解析，也支持 `~`。memory 不创建数据库，sqlite 不需要服务器地址。

PostgreSQL 示例：

```yaml
database:
  backend: postgres
  postgres_url: "$DATABASE_URL"
  pool_size: 5
  pool_recycle: 300
  command_timeout: 30.0
```

DATABASE_URL 放在服务启动环境或现有 .env 中，例如 `postgresql://user:password@host:5432/mini_deerflow`。示例值不是实际凭据，不要把真实密码提交到 YAML。
本实现接受普通 postgresql/postgres URL，以及 postgresql+asyncpg、postgresql+psycopg URL；内部为 ORM 与 saver 转成各自需要的形式，不通过字符串替换密码内容来改驱动。
引用值在启动时解析；修改连接环境变量同样需要重启。

数据库应由操作员提前创建，并使用专门的教学库。postgres 连接失败或依赖缺失会停止启动，不自动退回内存，否则操作员可能误以为已经落库。

## 四、依赖与启动

SQLite 驱动属于基础依赖。Teacher 目录可执行 `uv sync --extra dev`；PostgreSQL 再加 `--extra postgres`。

作业属于 backend 工作区，在仓库 backend 目录执行：

```powershell
uv sync --package mini-deerflow-backend --extra dev --extra postgres
```

之后进入相应教学项目目录启动：

```powershell
python -m app.cli --reload
```

PostgreSQL checkpoint 使用的 psycopg 在 Windows 要求 Selector 事件循环，CLI 已在 Uvicorn 创建循环前设置。
若绕过 CLI 自行调用 asyncio.run 或直接启动 Uvicorn，也要满足这一约束；不能在已经运行的 Proactor 循环中临时切换。

## 五、代码如何阅读

路径相对当前教学项目，Teacher 与作业保持同一存储模块布局：

1. `harness/mini_deerflow/persistence/config.py`：配置字段与校验。
2. `harness/mini_deerflow/persistence/provider.py`：open_storage 三分支、连接地址转换、启动与关闭顺序。
3. `../harness/mini_deerflow/runtime/run_store/run_sql.py`：ORM 表、put/get/update_status。
4. `harness/mini_deerflow/runtime/run_store/`：存储契约与内存实现。
5. `harness/mini_deerflow/config.py`：加载 YAML、规范化数据库目录。
6. `app/gateway/app.py`：把同一存储上下文的两个依赖分别交给 Agent 和 Manager。
7. Teacher 的 `app/gateway/agent_runtime.py`、作业的 `harness/mini_deerflow/runtime/agent_runtime.py`：冻结 database 启动快照。
8. `tests/test_database_storage.py`：真实 SQLite 关闭重开与假模型图执行。

## 六、重点理解的实现

### 每次读写使用短 Session

Store 不在整个 Agent 执行期间持有事务。每次 put/update_status 使用 session_factory.begin，退出时提交或回滚；get 使用短 Session，转换成 RunSnapshot 后返回。
SQLAlchemy ORM 对象不直接交给路由，避免依赖已退出的 Session 或意外触发延迟加载。

put 使用对应方言的 ON CONFLICT 更新，保持内存实现“同 ID 可覆盖”的基础契约；它不是请求级幂等创建机制。
update_status 根据 rowcount 返回是否找到记录，不存在时 Manager 仍抛业务异常。
SQLite 读回的 datetime 可能没有时区，转换时恢复为 UTC，保证与内存和 PostgreSQL 的公开快照一致。

### SQLite 同文件不等于同事务

ORM 与 checkpointer 使用各自连接，连接设置 WAL、busy timeout，缓解本地读写竞争。WAL 不能消除单写者限制，也不能让 Run 终态与 checkpoint 提交自动成为原子事务。
两者之间需要更强一致性或故障恢复时，必须另行制定协议，不能靠“同一个 .db 文件”推导出已经一致提交。

### 启动失败和取消也要退出资源

open_storage 使用 AsyncExitStack，在建表前登记引擎释放，获取 saver 连接/池后登记上下文退出。这样 setup 失败也会关闭已创建资源。
finally 通过 Task + shield 排空关闭操作；shield 只隔离外层取消传播，显式等待循环负责确保关闭真正结束，然后重新传播取消。
取消清理不是强杀线程，也不能撤销已经提交的数据库记录。

### 数据库不能动态切换

配置缓存仍能读到 YAML 修改，但运行适配器继续使用启动时的 database 快照并记录重启提示。旧 Run 可能还在写 checkpoint，不能把它悄悄换到另一库。

## 七、重启后的行为和当前限制

- 已确认提交的 Run 元数据与 checkpoint 可以重开读取；新 Agent 使用相同 thread_id 可以继续历史状态。
- memory 后端不保留跨上下文数据，重启后也不会恢复。
- 旧 asyncio.Task 不会复活。历史记录中的 running 只代表最后保存状态，不保证现在仍有任务执行。本次没有自动续跑或遗留执行回收策略。
- 后续已接入 [数据库对话与事件重放](stage-08-conversations.md)：数据库模式下使用持久化事件桥，历史输出可重放；memory 模式仍有内存日志窗口限制。
- 未实现任务租约和分布式取消，不应以此运行多个 worker 后宣称任务归属与接管已解决。
- 从 memory 切到 SQLite 不会自动搬迁旧内存数据；从 SQLite 切 PostgreSQL 也不自动导入历史。
- 用户身份访问控制仍沿用教学范围，数据库后端不是认证授权系统。

## 八、验证与面试表达

当前检查覆盖：SQLite 实际建表、重复 put、状态更新、用户筛选、UTC 时间；关闭重开后记录恢复；LangGraph checkpoint 恢复；完整 Gateway 生命周期重进后延续对话；内存模式不恢复；凭据 URL 转换；关闭任务取消排空；PostgreSQL 方言 SQL 编译。

专用 PostgreSQL 联调入口使用 MINI_DEERFLOW_TEST_POSTGRES_URL，不自动拿生产 DATABASE_URL 做测试。未提供专用库时测试会明确跳过，这不等于 PostgreSQL 服务联调已经通过。

面试时可以说：统一数据库配置控制 Run 元数据和 checkpoint，ORM 与 LangGraph saver 各自拥有连接，通过 Gateway 的异步上下文统一管理生命周期；同时明确区分“数据落库”“事件重放”和“任务续跑”，不把它们混成同一能力。
