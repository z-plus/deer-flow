"""SQLAlchemy 异步 RunStore；同一份表模型支持 SQLite 与 PostgreSQL。

对应 DeerFlow persistence/run/{model,sql}.py 的分层。只实现当前教学
RunSnapshot 字段，不复制生产的租约、幂等请求和事件存储表。
"""

from datetime import UTC, datetime

from sqlalchemy import DateTime, String, Text, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from mini_deerflow.runtime.run_schemas import RunSnapshot, RunStatus
from mini_deerflow.runtime.run_store.base import RunStore


class Base(DeclarativeBase):
    pass


class RunRow(Base):
    # 加 mini 前缀，避免与 LangGraph 或其他应用表混淆。不要把此库指向
    # DeerFlow 生产数据库来冒充共享其 schema，本项目是独立教学应用。
    __tablename__ = "mini_runs"
    run_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    thread_id: Mapped[str] = mapped_column(Text, index=True)
    user_id: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


def utc(value: datetime) -> datetime:
    # SQLite DateTime 读回可能没有 tzinfo，契约统一恢复 UTC aware 时间。
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class SqlRunStore(RunStore):
    def __init__(self, session_factory, *, dialect: str):
        self._sessions = session_factory
        self._insert = sqlite_insert if dialect == "sqlite" else postgres_insert

    def _put_statement(self, snapshot: RunSnapshot):
        values = {
            name: getattr(snapshot, name)
            for name in (
                "run_id",
                "thread_id",
                "user_id",
                "status",
                "created_at",
                "updated_at",
                "error",
            )
        }
        values["status"] = snapshot.status.value
        statement = self._insert(RunRow).values(**values)
        statement = statement.on_conflict_do_update(
            index_elements=[RunRow.run_id],
            set_={key: value for key, value in values.items() if key != "run_id"},
        )
        return statement

    async def put(self, snapshot: RunSnapshot) -> None:
        # 每次操作使用短事务，退出 begin 时提交或回滚；绝不在整个 Agent
        # 执行期间占着一个 Session 等待模型。返回时表示提交已确认。
        async with self._sessions.begin() as session:
            await session.execute(self._put_statement(snapshot))

    async def create_run(self, snapshot: RunSnapshot, *, message: str) -> None:
        from sqlalchemy import text
        from mini_deerflow.persistence.conversations import ThreadRow, TurnRow

        async with self._sessions.begin() as session:
            if self._insert is sqlite_insert:
                await session.execute(text("BEGIN IMMEDIATE"))
            # 兼容直接调用旧 Run API 的客户端：首次发送时创建 Thread。
            # 已存在的记录不覆盖归属，随后在事务内核对，拒绝跨用户复用 ID。
            await session.execute(
                self._insert(ThreadRow)
                .values(
                    thread_id=snapshot.thread_id,
                    user_id=snapshot.user_id,
                    title="新对话",
                    created_at=snapshot.created_at,
                    updated_at=snapshot.created_at,
                )
                .on_conflict_do_nothing(index_elements=[ThreadRow.thread_id])
            )
            thread = await session.scalar(
                select(ThreadRow)
                .where(ThreadRow.thread_id == snapshot.thread_id)
                .with_for_update()
            )
            if thread.user_id != snapshot.user_id:
                raise PermissionError("会话不属于当前用户")
            if thread.title == "新对话":
                thread.title = message[:28]
            thread.updated_at = snapshot.created_at
            await session.execute(self._put_statement(snapshot))
            session.add(
                TurnRow(
                    run_id=snapshot.run_id,
                    thread_id=snapshot.thread_id,
                    content=message,
                    event_seq=0,
                )
            )

    async def get(
        self, run_id: str, *, user_id: str | None = None
    ) -> RunSnapshot | None:
        statement = select(RunRow).where(RunRow.run_id == run_id)
        if user_id is not None:
            statement = statement.where(RunRow.user_id == user_id)
        async with self._sessions() as session:
            row = await session.scalar(statement)
            if row is None:
                return None
            # 脱离 Session 返回普通数据对象，不把 ORM 实例暴露给路由。
            return RunSnapshot(
                row.run_id,
                row.thread_id,
                row.user_id,
                RunStatus(row.status),
                utc(row.created_at),
                utc(row.updated_at),
                row.error,
            )

    async def update_status(
        self, run_id: str, status: RunStatus, *, error: str | None = None
    ) -> bool:
        statement = (
            update(RunRow)
            .where(RunRow.run_id == run_id)
            .values(status=status.value, error=error, updated_at=datetime.now(UTC))
        )
        async with self._sessions.begin() as session:
            result = await session.execute(statement)
            return result.rowcount > 0

    # 不在 Store 中关闭共享引擎：连接池由 open_storage 的上下文拥有，
    # 与 checkpoint 一起在 Manager 排空后统一退出。
