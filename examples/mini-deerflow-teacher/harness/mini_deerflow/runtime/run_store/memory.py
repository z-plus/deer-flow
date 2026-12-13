"""进程内 RunStore，先保留已有字典行为，再为数据库实现建立替换边界。"""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime

from ..run_schemas import RunSnapshot, RunStatus
from .base import RunStore


class MemoryRunStore(RunStore):
    def __init__(self):
        self._runs: dict[str, RunSnapshot] = {}
        self._thread_owners: dict[str, str] = {}
        self._owner_lock = asyncio.Lock()
        # 锁由存储持有：即使不同调用方直接使用同一个 Store，也要经过
        # 相同的原子更新边界。它只用于同一事件循环，不是跨线程/进程锁。
        self._lock = asyncio.Lock()

    async def create_run(self, snapshot: RunSnapshot, *, message: str) -> None:
        # memory 没有 ThreadRow，也必须阻止不同用户共用同一个 checkpoint key。
        # 用独立归属锁串行检查与登记，并借用 put 存储锁保存 Run；
        # 仅本进程存活，不冒充持久线程目录。
        async with self._owner_lock:
            owner = self._thread_owners.get(snapshot.thread_id)
            if owner is not None and owner != snapshot.user_id:
                raise PermissionError("会话不属于当前用户")
            # 使用既有 put 扩展点；独立归属锁避免与 put 自己的存储锁自等。
            # put 失败时不登记归属，也不启动 Task，保留原来的存储异常契约。
            await self.put(snapshot)
            self._thread_owners[snapshot.thread_id] = snapshot.user_id

    async def put(self, snapshot: RunSnapshot) -> None:
        # await 锁是协作式等待；拿锁后只有内存操作，不等待网络或模型。
        async with self._lock:
            self._runs[snapshot.run_id] = replace(snapshot)

    async def get(
        self, run_id: str, *, user_id: str | None = None
    ) -> RunSnapshot | None:
        async with self._lock:
            snapshot = self._runs.get(run_id)
            if snapshot is None or user_id is not None and snapshot.user_id != user_id:
                return None
            # 不把内部可变对象直接交出去；否则查询者修改 status 就能绕过
            # update_status，未来替换成数据库后也会出现行为不一致。
            return replace(snapshot)

    async def update_status(
        self, run_id: str, status: RunStatus, *, error: str | None = None
    ) -> bool:
        async with self._lock:
            snapshot = self._runs.get(run_id)
            if snapshot is None:
                return False
            self._runs[run_id] = replace(
                snapshot, status=status, error=error, updated_at=datetime.now(UTC)
            )
            return True
