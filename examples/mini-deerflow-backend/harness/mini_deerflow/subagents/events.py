"""父工具把子执行快照组织成生命周期事件。

先看例子：父 Run=R，模型调用ID=call-1，服务端子执行ID=E。
    sequence=1：task_started，表示委派已被接收，可能仍在等待执行容量。
    sequence=2：task_running，message_index=1，子模型请求 add。
    sequence=3：task_running，message_index=2，add 返回结果。
    sequence=4：task_running，message_index=3，子模型输出最终答案。
    sequence=5：task_completed，子执行已经清理完资源，返回最终结果和用量。

这里有两种序号：sequence 统计事件，message_index 只统计步骤。
父工具第一次观察时子任务可能已完成，会在一次 flush 中补发多个步骤；
这些步骤可携带同一个“最新累计 usage”，不是每条步骤各自的消费。

TaskProgress 管一次委派的发布游标和事件形状，不运行子 Agent。
TaskEventPublisher 管当前父 Run 的事件桥入口，不负责采集步骤。
Gateway 使用发布入口，数据库模式先提交再供 SSE 读取；独立图使用
LangGraph custom writer。二选一，避免同一个事件从两条通道重复发布。
子循环只提供线程安全快照，不直接调用本文件的父流发布入口。
"""

import asyncio

from langgraph.config import get_stream_writer

PUBLISHER_KEY = "_task_event_publisher"
TASK_EVENT_TYPES = frozenset(
    {
        "task_started",
        "task_running",
        "task_completed",
        "task_failed",
        "task_cancelled",
        "task_timed_out",
    }
)


class TaskEventPublisher:
    """属于 Gateway 循环，绝不传入子 Agent 的运行 context。"""

    def __init__(self, bridge, run_id):
        # 此对象在 Gateway 循环内创建。桥的 Condition/数据库使用都属于它，
        # 后续同步线程要把工作交回这个 loop，不能自行开一个循环使用同一桥。
        self.bridge, self.run_id = bridge, run_id
        self.loop = asyncio.get_running_loop()

    async def publish(self, data):
        """发布一个受支持的事件；数据库提交失败会向上传播，不假装发布成功。"""
        if data.get("type") not in TASK_EVENT_TYPES:
            raise ValueError("未知子任务事件")
        # SSE 契约与 LangGraph custom 一致：event=custom，data.type=task_*。
        await self.bridge.publish(
            self.run_id, "custom", {**data, "run_id": self.run_id}
        )

    def publish_sync(self, data):
        """供同步工具线程调用；等待的是 Gateway 循环中的发布操作完成。"""
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self.loop:
            # 同一个循环若阻塞在 .result()，就无法执行 publish，形成自等死锁。
            raise RuntimeError(
                "不能在 Gateway 循环中同步阻塞等待事件发布，请使用异步 Agent 调用"
            )
        # 同步工具可在线程池运行；把桥接 I/O 交回 Gateway 循环并等待提交。
        asyncio.run_coroutine_threadsafe(self.publish(data), self.loop).result()


class TaskProgress:
    """一次 task 调用一个实例，sequence/cursor 不与其他任务共享。

    例如 steps 已有3条、cursor=1，flush 只发送第2、3条；发送成功后才推进。
    terminal 表示本实例已成功发过终态，不表示底层数据库提供 exactly-once。
    """

    def __init__(self, runtime, execution, prompt, subagent_type, model_name):
        self.execution = execution
        self.publisher = runtime.context.get(PUBLISHER_KEY)
        try:
            self.writer = get_stream_writer() if self.publisher is None else None
        except RuntimeError:
            # 直接调用工具函数的嵌入场景可能不在 LangGraph 中，没有流订阅者。
            self.writer = lambda _: None
        self.base = {
            # task_id 配对父工具消息，execution_id 区分真正执行。不同父 Run
            # 可产生相同 task_id，前端不能只用它做全局主键。
            "task_id": runtime.tool_call_id,
            "execution_id": execution.result.task_id,
            "description": prompt,
            "subagent_type": subagent_type,
            "model_name": model_name,
        }
        self.sequence = 0
        self.cursor = 0
        self.terminal = False

    def _payload(self, kind, **values):
        # 开始、每条步骤和结束都占一个 sequence；重放仍应按稳定步骤身份
        # 去重，不能把 sequence 当作所有任务共享的全局顺序。
        self.sequence += 1
        return {**self.base, "type": kind, "sequence": self.sequence, **values}

    async def emit(self, kind, **values):
        """只选择一个发布出口；不同时调用 publisher 和 writer。"""
        data = self._payload(kind, **values)
        if self.publisher is not None:
            await self.publisher.publish(data)
        else:
            self.writer(data)

    def emit_sync(self, kind, **values):
        data = self._payload(kind, **values)
        if self.publisher is not None:
            self.publisher.publish_sync(data)
        else:
            self.writer(data)

    def _pending(self):
        # snapshot_progress 在锁内复制，返回后锁已释放。后面的事件 I/O
        # 可以 await，不会持有子执行的进度锁导致它无法继续写进度。
        steps, usage = self.execution.result.snapshot_progress()
        return steps, usage

    async def flush(self):
        """把快照里尚未发布的步骤补齐；不会等待子 Agent 产生下一步。"""
        steps, usage = self._pending()
        while self.cursor < len(steps):
            index = self.cursor
            await self.emit(
                "task_running",
                status="running",
                message_index=index + 1,
                total_messages=len(steps),
                message=steps[index],
                usage=usage,
            )
            self.cursor += 1
            # cursor 在 await 成功后才推进；中途失败/取消可能重试同一索引，
            # 因此前端最终应以 execution_id + message_index 合并步骤。

    def flush_sync(self):
        steps, usage = self._pending()
        while self.cursor < len(steps):
            index = self.cursor
            self.emit_sync(
                "task_running",
                status="running",
                message_index=index + 1,
                total_messages=len(steps),
                message=steps[index],
                usage=usage,
            )
            self.cursor += 1

    def _terminal(self):
        """把实际子终态映射成事件类型，不根据模型正文猜成功或失败。"""
        result = self.execution.result
        kind = {
            "completed": "task_completed",
            "failed": "task_failed",
            "cancelled": "task_cancelled",
            "timed_out": "task_timed_out",
        }.get(result.status)
        if kind is None:
            raise RuntimeError("子执行尚未结束，不能发布终态")
        return kind, {
            "status": result.status.value,
            "result": result.result,
            "error": result.error,
            "stop_reason": result.stop_reason,
            "usage": dict(result.token_usage),
            "total_messages": self.cursor,
        }

    async def finish(self):
        """调用前必须先等子执行清理完成：先补齐步骤，再发一次终态。

        子任务最后几步可能在父工具等待完成期间产生，因此不能只发结束事件，
        否则短任务的全部步骤都可能来不及在轮询中展示。
        """
        if self.terminal:
            return
        await self.flush()
        kind, values = self._terminal()
        await self.emit(kind, **values)
        self.terminal = True

    def finish_sync(self):
        if self.terminal:
            return
        self.flush_sync()
        kind, values = self._terminal()
        self.emit_sync(kind, **values)
        self.terminal = True
