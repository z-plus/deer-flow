"""统一异步存储工厂，参照 DeerFlow 的引擎与 async checkpointer provider。

SQLite：SQLAlchemy+aiosqlite、AsyncSqliteSaver 共用同一文件。
PostgreSQL：ORM 使用 asyncpg，checkpoint 使用 psycopg 连接池。
不降级为内存；缺依赖、连接失败和建表失败均停止启动。
"""

import asyncio
import os
import re
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass

from langgraph.checkpoint.memory import InMemorySaver

from mini_deerflow.runtime.run_store import MemoryRunStore, RunStore
from .config import DatabaseConfig

# 存储退出和 Run 收尾共用同一取消排空契约，避免两份逻辑逐渐分叉。
from mini_deerflow.runtime.cancellation import await_drained as drain_close


@dataclass
class Storage:
    run_store: RunStore
    checkpointer: object
    conversations: object | None = None
    users: object | None = None


def postgres_urls(raw: str):
    from sqlalchemy.engine import make_url

    if raw.startswith("$"):
        name = raw[1:]
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise ValueError("数据库凭据引用必须是 $VARIABLE 格式")
        raw = os.environ.get(name, "")
    # 不在错误文本里回显连接串，避免凭据随日志泄漏。
    try:
        url = make_url(raw)
        if (
            url.drivername
            not in {
                "postgres",
                "postgresql",
                "postgresql+asyncpg",
                "postgresql+psycopg",
            }
            or not url.database
        ):
            raise ValueError
    except Exception:
        raise ValueError("需要有效的 PostgreSQL URL，且必须包含数据库名") from None
    return url.set(drivername="postgresql+asyncpg"), url.set(
        drivername="postgresql"
    ).render_as_string(hide_password=False)


@asynccontextmanager
async def open_storage(config: DatabaseConfig):
    """整个 Gateway 生命周期只进入一次，不在每个 HTTP 请求创建连接池。"""
    stack = AsyncExitStack()
    try:
        if config.backend == "memory":
            from .users import MemoryUserStore

            store = MemoryRunStore()
            stack.push_async_callback(store.aclose)
            yield Storage(store, InMemorySaver(), users=MemoryUserStore())
            return

        from sqlalchemy import event
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from mini_deerflow.runtime.run_store.run_sql import Base, SqlRunStore

        # 导入模型后再 create_all，确保会话和事件表也进入同一 metadata。
        from .conversations import ConversationStore
        from .users import UserStore

        if config.backend == "sqlite":
            import aiosqlite
            from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
            from sqlalchemy.engine import URL

            # mkdir 是阻塞操作，移出事件循环；路径已由 YAML 加载器规范化。
            await asyncio.to_thread(
                config.sqlite_path.parent.mkdir, parents=True, exist_ok=True
            )
            engine = create_async_engine(
                URL.create("sqlite+aiosqlite", database=str(config.sqlite_path))
            )

            @event.listens_for(engine.sync_engine, "connect")
            def sqlite_pragmas(connection, _record):
                # 每个 ORM 连接设置 WAL/超时，与生产的连接级配置一致。
                cursor = connection.cursor()
                try:
                    cursor.execute("PRAGMA journal_mode=WAL")
                    cursor.execute("PRAGMA synchronous=NORMAL")
                    cursor.execute("PRAGMA busy_timeout=30000")
                finally:
                    cursor.close()
        else:
            try:
                import asyncpg  # noqa: F401
                from psycopg.rows import dict_row
                from psycopg_pool import AsyncConnectionPool
                from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
            except ImportError:
                raise ImportError(
                    "PostgreSQL 后端需要安装本项目的 [postgres] 可选依赖"
                ) from None
            orm_url, saver_url = postgres_urls(config.postgres_url)
            engine = create_async_engine(
                orm_url,
                pool_size=config.pool_size,
                pool_recycle=config.pool_recycle,
                connect_args={"command_timeout": config.command_timeout},
            )

        # 先登记释放，再进行可能失败的初始化，保证建表或 saver.setup 失败
        # 也会退出已有资源。AsyncExitStack 按后进先出顺序关闭连接与引擎。
        stack.push_async_callback(engine.dispose)
        async with engine.begin() as connection:
            # 本项目当前只有新表初始化，生产的 Alembic 迁移尚未纳入；
            # create_all 不会替旧表改列，后续 schema 变更必须引入迁移。
            await connection.run_sync(Base.metadata.create_all)

        if config.backend == "sqlite":
            conn = await stack.enter_async_context(
                aiosqlite.connect(str(config.sqlite_path), timeout=30)
            )
            saver = AsyncSqliteSaver(conn)
            await saver.setup()
        else:
            pool = AsyncConnectionPool(
                saver_url,
                min_size=1,
                max_size=config.pool_size,
                open=False,
                kwargs={
                    "autocommit": True,
                    "prepare_threshold": 0,
                    "row_factory": dict_row,
                    "keepalives": 1,
                    "keepalives_idle": 60,
                    "keepalives_interval": 10,
                    "keepalives_count": 6,
                },
                check=AsyncConnectionPool.check_connection,
            )
            await stack.enter_async_context(pool)
            await pool.wait(timeout=config.command_timeout)
            saver = AsyncPostgresSaver(conn=pool)
            await saver.setup()
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        store = SqlRunStore(sessions, dialect=config.backend)
        yield Storage(
            store,
            saver,
            ConversationStore(sessions, dialect=config.backend),
            UserStore(sessions),
        )
    finally:
        # await 关闭必须真正完成；取消等待并不等于连接已归还或线程已结束。
        await drain_close(stack.aclose())
