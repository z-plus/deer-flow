"""会话目录、用户输入和展示事件的数据库存储。

参照 DeerFlow ThreadMetaRepository / RunEventStore 的职责边界，使用独立
表而不是把前端 JSON 写入 checkpoint。这里记录现有 SSE 事件，不冒充
生产完整 callback RunJournal。checkpoint 摘要不会删除这里的历史。
"""

from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import JSON, DateTime, Integer, String, Text, select, update, text
from sqlalchemy.orm import Mapped, mapped_column

from mini_deerflow.runtime.run_store.run_sql import Base, RunRow, utc


class ThreadRow(Base):
    __tablename__ = "mini_threads"
    thread_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(Text, index=True)
    title: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # 只用于一次性导入旧浏览器展示记录；新运行不再接受浏览器回答快照。
    legacy_messages: Mapped[list | None] = mapped_column(JSON, nullable=True)


class TurnRow(Base):
    __tablename__ = "mini_turns"
    run_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    thread_id: Mapped[str] = mapped_column(String(64), index=True)
    content: Mapped[str] = mapped_column(Text)
    event_seq: Mapped[int] = mapped_column(Integer, default=0)


class EventRow(Base):
    __tablename__ = "mini_run_events"
    run_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    seq: Mapped[int] = mapped_column(Integer, primary_key=True)
    event: Mapped[str] = mapped_column(String(32))
    data: Mapped[dict | list | str | None] = mapped_column(JSON)


class ConversationStore:
    def __init__(self, sessions, *, dialect):
        self._sessions, self.dialect = sessions, dialect
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert
        from sqlalchemy.dialects.postgresql import insert as postgres_insert

        self._insert = sqlite_insert if dialect == "sqlite" else postgres_insert

    @staticmethod
    def summary(row):
        return {
            "id": row.thread_id,
            "title": row.title,
            "user": row.user_id,
            "createdAt": utc(row.created_at).isoformat(),
            "updatedAt": utc(row.updated_at).isoformat(),
        }

    async def create(self, user_id, *, thread_id=None, title="新对话"):
        now = datetime.now(UTC)
        row = ThreadRow(
            thread_id=thread_id or str(uuid4()),
            user_id=user_id,
            title=title,
            created_at=now,
            updated_at=now,
        )
        async with self._sessions.begin() as session:
            session.add(row)
        return self.summary(row)

    async def list(self, user_id):
        async with self._sessions() as session:
            rows = (
                await session.scalars(
                    select(ThreadRow)
                    .where(ThreadRow.user_id == user_id)
                    .order_by(ThreadRow.updated_at.desc(), ThreadRow.thread_id)
                )
            ).all()
            return [self.summary(row) for row in rows]

    async def import_legacy(self, conversations, user_id):
        # 导入所有旧会话使用一个事务。重复请求不覆盖已迁入的数据，保证
        # 网络确认丢失后重试不会把新回答覆盖成旧浏览器快照。
        async with self._sessions.begin() as session:
            if self.dialect == "sqlite":
                await session.execute(text("BEGIN IMMEDIATE"))
            for chat in conversations:
                now = datetime.now(UTC)
                await session.execute(
                    self._insert(ThreadRow)
                    .values(
                        thread_id=chat["id"],
                        user_id=user_id,
                        title=chat["title"],
                        created_at=now,
                        updated_at=now,
                    )
                    .on_conflict_do_nothing(index_elements=[ThreadRow.thread_id])
                )
                row = await session.scalar(
                    select(ThreadRow)
                    .where(ThreadRow.thread_id == chat["id"])
                    .with_for_update()
                )
                if row is not None and row.user_id != user_id:
                    raise PermissionError("会话不属于当前用户")
                if row.legacy_messages is None:
                    existing = set(
                        (
                            await session.scalars(
                                select(TurnRow.run_id).where(
                                    TurnRow.thread_id == row.thread_id
                                )
                            )
                        ).all()
                    )
                    messages = chat["messages"]
                    # 部署新服务后旧前端可能已产生数据库轮次，迁入旧快照时
                    # 跳过相同 runId 的回答及其前一条用户消息，防止重复展示。
                    row.legacy_messages = [
                        # 去重之后才删除客户端服务器引用，兼顾迁移幂等与授权。
                        {
                            key: value
                            for key, value in message.items()
                            if key not in {"runId", "storedEvents", "cursor", "live"}
                        }
                        for i, message in enumerate(messages)
                        if message.get("runId") not in existing
                        and not (
                            message.get("role") == "user"
                            and i + 1 < len(messages)
                            and messages[i + 1].get("runId") in existing
                        )
                    ]
        return {"imported": len(conversations)}

    async def events(self, run_id, *, after=0, limit=500):
        async with self._sessions() as session:
            rows = (
                await session.scalars(
                    select(EventRow)
                    .where(EventRow.run_id == run_id, EventRow.seq > after)
                    .order_by(EventRow.seq)
                    .limit(limit)
                )
            ).all()
            return [
                {
                    "id": f"db-{row.seq}",
                    "seq": row.seq,
                    "event": row.event,
                    "data": row.data,
                }
                for row in rows
            ]

    async def append_event(self, run_id, event, data):
        async with self._sessions.begin() as session:
            # 在数据库中分配序号并写入事件，提交成功才允许订阅者看见。
            # 不使用进程内 max(seq)+1，避免并发生产者生成相同序号。
            seq = await session.scalar(
                update(TurnRow)
                .where(TurnRow.run_id == run_id)
                .values(event_seq=TurnRow.event_seq + 1)
                .returning(TurnRow.event_seq)
            )
            if seq is None:
                raise LookupError("运行尚未登记用户输入")
            session.add(EventRow(run_id=run_id, seq=seq, event=event, data=data))

    async def detail(self, thread_id, user_id):
        async with self._sessions() as session:
            row = await session.scalar(
                select(ThreadRow).where(
                    ThreadRow.thread_id == thread_id, ThreadRow.user_id == user_id
                )
            )
            if row is None:
                return None
            result = self.summary(row)
            result["messages"] = list(row.legacy_messages or [])
            pairs = (
                await session.execute(
                    select(TurnRow, RunRow)
                    .join(RunRow, RunRow.run_id == TurnRow.run_id)
                    .where(TurnRow.thread_id == thread_id)
                    .order_by(RunRow.created_at, RunRow.run_id)
                )
            ).all()
            for turn, run in pairs:
                # 消息原文来自服务端登记，回答由事件重建；不接受前端逐 token
                # 回写，关闭页面也不会中断数据库里的内容保存。
                result["messages"].append(
                    {
                        "id": run.run_id + "-user",
                        "role": "user",
                        "content": turn.content,
                    }
                )
                result["messages"].append(
                    {
                        "id": run.run_id,
                        "role": "assistant",
                        "content": "",
                        "reasoning": "",
                        "blocks": [],
                        "events": [],
                        "cursor": "",
                        "runId": run.run_id,
                        "status": run.status,
                        "error": run.error or "",
                    }
                )
        # 分页读取所有事件，避免 SQL IN 参数上限；大历史分页 UI 留待后续，
        # 这里不能只返回前 500 条并悄悄当成完整回答。
        run_ids = {turn.run_id for turn, _ in pairs}
        for reply in result["messages"]:
            if reply.get("role") == "assistant" and reply.get("runId") in run_ids:
                reply["storedEvents"] = await self.history(reply["runId"])
        return result

    async def history(self, run_id):
        """完整读取某轮已提交事件，供首次恢复与终态确认共用。"""
        events, after = [], 0
        while batch := await self.events(run_id, after=after):
            events.extend(batch)
            after = batch[-1]["seq"]
        return events
