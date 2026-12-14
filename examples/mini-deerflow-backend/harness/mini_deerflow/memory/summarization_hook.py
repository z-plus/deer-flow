"""删除旧消息前保存记忆素材；对应生产 memory/summarization_hook.py。

例：旧轮次即将被摘要删除，after_agent 只能看见压缩后的列表，因此先将旧轮次
独立入队，立即符合后台处理条件。立即入队不等于立即持久化，进程崩溃仍会丢队列。
"""

from .messages import capture
from mini_deerflow.middleware.memory_middleware import identity


class MemoryFlushHook:
    def __init__(self, manager):
        """只借用主图的共享后端，不在每次摘要时创建队列或模型客户端。"""
        self.manager = manager

    def __call__(self, messages, runtime):
        """同步入队；没有可提取的人类+最终回答素材时无需阻止摘要。"""
        user_id, thread_id = identity(runtime)
        if not capture(messages):
            return True
        return self.manager.add(thread_id, messages, user_id=user_id, immediate=True)

    async def acall(self, messages, runtime):
        """只等待队列接收，不等提取模型完成；队列拒绝时摘要保留原历史。"""
        user_id, thread_id = identity(runtime)
        if not capture(messages):
            return True
        return await self.manager.aadd(
            thread_id, messages, user_id=user_id, immediate=True
        )
