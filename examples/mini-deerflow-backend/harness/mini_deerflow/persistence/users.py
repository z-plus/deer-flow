"""用户持久化：SQL 与内存遵守同一个身份数据契约。

例：注册 alice@example.com 得到服务器生成的 UUID；Thread、Run 和 MCP
后续使用 UUID，不使用邮箱或模型提交的 user_id。密码只保存 bcrypt 哈希。
SQL Session 每次操作独立创建，Engine 仍由 open_storage 统一拥有。
"""

import asyncio
from dataclasses import dataclass, field, replace
from uuid import uuid4

from sqlalchemy import Boolean, Integer, String, Text, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column

from mini_deerflow.runtime.run_store.run_sql import Base


@dataclass(frozen=True)
class User:
    id: str
    email: str
    password_hash: str = field(repr=False)
    token_version: int = 0
    disabled: bool = False

    def public(self):
        # 禁止 model_dump/asdict 整个内部对象，避免把哈希写进 HTTP 响应或日志。
        return {"id": self.id, "email": self.email}


class UserRow(Base):
    __tablename__ = "mini_users"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    email: Mapped[str] = mapped_column(String(254), unique=True)
    password_hash: Mapped[str] = mapped_column(Text)
    token_version: Mapped[int] = mapped_column(Integer, default=0)
    disabled: Mapped[bool] = mapped_column(Boolean, default=False)


class UserStore:
    def __init__(self, sessions):
        self.sessions = sessions

    @staticmethod
    def _user(row):
        return (
            None
            if row is None
            else User(
                row.id, row.email, row.password_hash, row.token_version, row.disabled
            )
        )

    async def get(self, user_id):
        async with self.sessions() as session:
            return self._user(await session.get(UserRow, user_id))

    async def by_email(self, email):
        async with self.sessions() as session:
            return self._user(
                await session.scalar(select(UserRow).where(UserRow.email == email))
            )

    async def create(self, email, password_hash):
        user = User(str(uuid4()), email, password_hash)
        try:
            async with self.sessions.begin() as session:
                session.add(
                    UserRow(
                        **{
                            name: getattr(user, name)
                            for name in User.__dataclass_fields__
                        }
                    )
                )
        except IntegrityError:
            # 唯一约束才是并发注册的最终边界；不能仅靠先查邮箱不存在。
            raise ValueError("邮箱已注册") from None
        return user

    async def change_password(self, user_id, password_hash):
        async with self.sessions.begin() as session:
            # 修改密码与递增版本同一条 UPDATE，旧 JWT 即使尚未过期也将失效。
            await session.execute(
                update(UserRow)
                .where(UserRow.id == user_id)
                .values(
                    password_hash=password_hash, token_version=UserRow.token_version + 1
                )
            )
        return await self.get(user_id)


class MemoryUserStore:
    """仅随进程存活；database=memory 不宣称用户可跨重启保存。"""

    def __init__(self):
        self.users = {}
        self.lock = asyncio.Lock()

    async def get(self, user_id):
        return self.users.get(user_id)

    async def by_email(self, email):
        return next((u for u in self.users.values() if u.email == email), None)

    async def create(self, email, password_hash):
        async with self.lock:
            if await self.by_email(email):
                raise ValueError("邮箱已注册")
            user = User(str(uuid4()), email, password_hash)
            self.users[user.id] = user
            return user

    async def change_password(self, user_id, password_hash):
        async with self.lock:
            user = self.users[user_id]
            user = replace(
                user, password_hash=password_hash, token_version=user.token_version + 1
            )
            self.users[user_id] = user
            return user
