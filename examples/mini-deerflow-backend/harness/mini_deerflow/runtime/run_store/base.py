"""Run 元数据存储契约，对照 DeerFlow runtime/runs/store/base.py。

本课只纳入调度器实际使用的 put/get/update_status，不提前复制租约、
幂等、分页和恢复接口。生产使用字典记录，本课保留既有 RunSnapshot，
put 接收完整快照；这是数据表示简化，不改变读写与资源归属的分层。
"""

from abc import ABC, abstractmethod

from ..run_schemas import RunSnapshot, RunStatus


class RunStore(ABC):
    """异步接口表示调用方必须等待读写完成，不代表实现一定使用线程。

    内存实现没有阻塞 I/O，可以直接完成；未来数据库实现不能在这些
    async 方法里直接执行阻塞 SQL。存储不创建 Task、不发布 SSE。
    """

    async def create_run(self, snapshot: RunSnapshot, *, message: str) -> None:
        """登记执行与输入；数据库实现覆盖此方法，用同一事务保存会话轮次。

        基础内存模式仍只保存元数据，不虚构持久化会话能力。
        """
        await self.put(snapshot)

    @abstractmethod
    async def put(self, snapshot: RunSnapshot) -> None:
        """保存记录的独立副本；调用返回后才能认为登记成功。

        与生产基础 put 一样允许写入同 ID；本课 run_id 由服务端生成，
        尚不提供请求级幂等创建，不能将覆盖行为当成幂等协议。
        """

    @abstractmethod
    async def get(
        self, run_id: str, *, user_id: str | None = None
    ) -> RunSnapshot | None:
        """返回独立副本，不存在或归属不符返回 None。

        user_id=None 与生产基础接口一样不筛选用户。本课 Manager 沿用
        现有按 ID 查询入口，这个可选条件不等于已经完成 HTTP 身份认证。
        """

    @abstractmethod
    async def update_status(
        self, run_id: str, status: RunStatus, *, error: str | None = None
    ) -> bool:
        """原子修改状态、错误、更新时间；明确未找到记录时返回 False。

        状态转换顺序由 Manager 决定，存储只保证这几个字段一起更新。
        本课没有跨进程取消竞争或终态条件更新，不能宣称任意覆盖已安全。
        """

    async def aclose(self) -> None:
        """释放实现持有的资源；内存实现无需关闭连接，默认不做操作。

        这是教学项目显式依赖所有权的关闭入口，不声称生产 RunStore
        基础接口原样具有此方法。关闭前必须先排空使用它的 Manager。
        """
