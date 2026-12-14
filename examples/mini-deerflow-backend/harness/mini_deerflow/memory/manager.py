"""记忆后端契约：中间件只认识接口，不负责模型提取或磁盘布局。

例：用户先在 Thread A 说“解释 asyncio 时请详细举例”，后端提取偏好；
Thread B 再通过 get_context(user_id) 读取同一用户的记忆。不同用户不共享。
对应生产 agents/memory/manager.py 的 add/aadd、get_context 与关闭边界。
"""

from abc import ABC, abstractmethod
import asyncio


class MemoryManager(ABC):
    @abstractmethod
    def add(self, thread_id, messages, *, user_id, immediate=False):
        """提交不可变消息快照，返回是否接收入队；immediate 用于摘要前捕获。"""

    @abstractmethod
    def get_context(self, user_id, *, query=None):
        """读取并格式化这个用户的记忆；不得混入其他用户的桶。"""

    @abstractmethod
    def close(self):
        """停止接收并排空已接收任务；返回时不能再有后台文件写入。"""

    @property
    def injection_enabled(self):
        """后端可以只关闭注入而保留捕获；默认允许，中间件据此清理旧提示。"""
        return True

    async def aadd(self, thread_id, messages, *, user_id, immediate=False):
        """文件/锁操作在线程池执行，await 只挂起当前协程。

        外层取消不能强杀线程；await_drained 等线程操作结束后再传递取消，
        避免 Gateway 关闭记忆服务后，遗留的入队线程又写回任务。
        """
        from mini_deerflow.runtime.cancellation import await_drained

        return await await_drained(
            asyncio.to_thread(
                self.add, thread_id, messages, user_id=user_id, immediate=immediate
            )
        )

    async def aget_context(self, user_id, *, query=None):
        """从线程池读取磁盘，取消时排空这次读取，不在 Gateway 循环阻塞 I/O。"""
        from mini_deerflow.runtime.cancellation import await_drained

        return await await_drained(
            asyncio.to_thread(self.get_context, user_id, query=query)
        )

    async def aclose(self):
        """join 等待后台工作属于阻塞操作，必须在线程池完成再释放服务依赖。"""
        from mini_deerflow.runtime.cancellation import await_drained

        await await_drained(asyncio.to_thread(self.close))
