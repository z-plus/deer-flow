"""异步 Run 的核心生命周期管理。

这个模块属于 Harness，不依赖 FastAPI。它只关心如何登记一次 Agent 执行、
如何在后台运行它，以及如何向调用方提供可查询的状态快照。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from collections.abc import AsyncIterator
from typing import Any, Protocol
from uuid import uuid4

from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage

from mini_deerflow.checkpoints import thread_config
from mini_deerflow.streaming import StreamBridge, StreamGap


class AgentRuntime(Protocol):
    """RunManager 调用 Agent 所需的最小异步接口。

    Protocol 使用“结构化类型”：真实 Agent 不需要继承这个类，只要提供
    相同签名的 ``ainvoke`` 方法，就可以交给 RunManager 使用。
    """

    async def ainvoke(
        self,
        input: dict[str, Any],
        *,
        config: dict[str, Any],
        context: dict[str, str],
    ) -> dict[str, Any]: ...

    def astream(
        self,
        input: dict[str, Any],
        *,
        config: dict[str, Any],
        context: dict[str, str],
        stream_mode: str,
    ) -> AsyncIterator[Any]: ...


class RunStatus(StrEnum):
    """一次 Run 的生命周期状态。"""

    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class RunNotFoundError(LookupError):
    """请求的 Run 不存在时抛出。"""


@dataclass
class RunSnapshot:
    """可安全返回给调用方的 Run 状态快照。

    output 只在成功时有值，error 只在失败时有值。时间统一使用 UTC，
    避免服务运行在不同时区时产生歧义。
    """

    run_id: str
    thread_id: str
    user_id: str
    status: RunStatus
    created_at: datetime
    updated_at: datetime
    output: str | None = None
    error: str | None = None


class RunManager:
    """在单进程内管理异步 Agent Run。

    ``_runs`` 保存可查询的业务状态，``_tasks`` 保存正在执行的 asyncio
    任务。两者职责不同：任务结束后可以从 _tasks 移除，但 Run 快照仍需
    保留，供客户端继续查询结果。
    """

    def __init__(self, agent: AgentRuntime, bridge: StreamBridge, *, stream_retention_seconds: float = 300):
        if stream_retention_seconds < 0:
            raise ValueError("事件保留时间不能小于 0")
        self._stream_retention_seconds = stream_retention_seconds
        # 回收任务必须保留强引用，并在关闭时取消和等待。
        self._cleanup_tasks: dict[str, asyncio.Task[None]] = {}
        self._expired_streams: set[str] = set()
        self._closing = False
        # 依赖注入：Manager 只依赖 ainvoke 契约，不负责创建具体模型或 Agent。
        self._agent = agent
        # StreamBridge 只传递事件，不负责 Run 状态和 Agent 执行。
        self._bridge = bridge
        # 教学阶段使用内存字典；后续持久化阶段会替换为数据库仓库。
        self._runs: dict[str, RunSnapshot] = {}
        # 保留强引用，避免后台任务在完成前丢失，也方便应用关闭时统一取消。
        self._tasks: dict[str, asyncio.Task[None]] = {}
        # HTTP 请求和后台任务可能同时读写字典，因此所有共享状态都经过锁。
        self._lock = asyncio.Lock()

    async def create_run(
        self,
        *,
        thread_id: str,
        user_id: str,
        message: str,
    ) -> RunSnapshot:
        """创建 Run 并立即返回 queued 快照。"""

        if not message.strip():
            raise ValueError("message 不能为空")

        # run_id 标识“一次执行”；它与表示“对话历史”的 thread_id 不同。
        run_id = uuid4().hex
        now = datetime.now(UTC)
        snapshot = RunSnapshot(
            run_id=run_id,
            thread_id=thread_id,
            user_id=user_id,
            status=RunStatus.QUEUED,
            created_at=now,
            updated_at=now,
        )
        async with self._lock:
            if self._closing:
                raise ValueError("RunManager 正在关闭，不能创建新 Run")
            # 必须先登记 queued 快照，再启动后台任务。这样后台任务无论多快
            # 开始，都能找到对应 Run 并把它更新为 running。
            self._runs[run_id] = snapshot
            task = asyncio.create_task(
                self._execute(run_id=run_id, message=message),
                name=f"mini-deerflow-run-{run_id}",
            )
            self._tasks[run_id] = task
            # 任务完成后只清理 asyncio Task；RunSnapshot 继续保留供查询。
            task.add_done_callback(lambda _: self._tasks.pop(run_id, None))
        # 返回副本，防止路由或其他调用方直接修改 Manager 内部对象。
        return replace(snapshot)

    async def get_run(self, run_id: str) -> RunSnapshot:
        """读取 Run 的最新快照。"""

        async with self._lock:
            snapshot = self._runs.get(run_id)
            if snapshot is None:
                raise RunNotFoundError(f"Run 不存在: {run_id}")
            return replace(snapshot)

    async def stream(
        self,
        run_id: str,
        *,
        last_event_id: str | None = None,
    ) -> AsyncIterator[Any]:
        """订阅指定 Run 的事件；不存在的 Run 必须先报错。"""

        await self.get_run(run_id)
        # 日志已回收时不能重新创建一个空流，否则订阅者会永久等待。
        if run_id in self._expired_streams:
            yield StreamGap(last_event_id, None, None)
            return
        async for event in self._bridge.subscribe(
            run_id,
            last_event_id=last_event_id,
        ):
            yield event

    async def cancel_run(self, run_id: str) -> RunSnapshot:
        """取消仍在执行的 Run，并返回取消后的快照。"""

        await self.get_run(run_id)
        task = self._tasks.get(run_id)
        if task is not None and not task.done():
            # 同时到达的多个取消请求只发送一次取消信号，避免打断清理代码。
            if not task.cancelling():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        # 协程开始之前就被取消时，其内部 except/finally 都不会执行。
        # 此处补齐终态与 END；已完成或失败的 Run 不会被覆盖。
        snapshot = await self.get_run(run_id)
        if snapshot.status in (RunStatus.QUEUED, RunStatus.RUNNING):
            await self._update(run_id, status=RunStatus.CANCELLED)
            await self._bridge.publish(run_id, "status", {"status": "cancelled"})
            await self._bridge.publish_end(run_id)
        if run_id not in self._expired_streams:
            self._schedule_cleanup(run_id)
        return await self.get_run(run_id)

    async def aclose(self) -> None:
        """取消仍在执行的后台任务，用于应用关闭。"""

        self._closing = True
        # 复用公开取消方法，让尚未启动的任务也能进入 cancelled 终态。
        for run_id in list(self._tasks):
            await self.cancel_run(run_id)
        tasks = list(self._cleanup_tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._cleanup_tasks.clear()

    def _schedule_cleanup(self, run_id: str) -> None:
        """每个 Run 只安排一次延迟回收，保留短暂的断线续传窗口。"""

        if self._closing or run_id in self._cleanup_tasks:
            return

        async def cleanup_later() -> None:
            await asyncio.sleep(self._stream_retention_seconds)
            # 在真正释放日志前标记过期，使后续订阅返回 Gap 而非等待新数据。
            self._expired_streams.add(run_id)
            await self._bridge.cleanup(run_id)

        task = asyncio.create_task(cleanup_later(), name=f"stream-cleanup-{run_id}")
        self._cleanup_tasks[run_id] = task

        def finished(done: asyncio.Task[None]) -> None:
            self._cleanup_tasks.pop(run_id, None)
            if not done.cancelled():
                # 主动取出异常，避免回收失败变成无人处理的后台任务异常。
                error = done.exception()
                if error is not None:
                    asyncio.get_running_loop().call_exception_handler(
                        {"message": "事件流回收失败", "exception": error}
                    )

        task.add_done_callback(finished)

    async def _execute(self, *, run_id: str, message: str) -> None:
        """在后台执行 Agent，并将成功或失败写回 Run 快照。"""

        try:
            # 将启动阶段也放进 try，确保此处取消同样执行终态处理。
            await self._update(run_id, status=RunStatus.RUNNING)
            await self._bridge.publish(run_id, "status", {"status": "running"})
            snapshot = await self.get_run(run_id)
            # thread_id 同时进入 checkpoint 配置和业务 Context：前者用于恢复
            # 对话状态，后者供 Agent/中间件读取本次请求所属的用户与 thread。
            output_parts: list[str] = []
            # 同一个字典传入整个图调用，供中间件按本次 Run 隔离运行状态。
            context = {
                "thread_id": snapshot.thread_id,
                "user_id": snapshot.user_id,
            }
            stream = self._agent.astream(
                {"messages": [HumanMessage(content=message)]},
                config=thread_config(snapshot.thread_id),
                context=context,
                stream_mode="messages",
            )
            # messages 模式返回 (消息块, 元数据)。这里只向客户端转发文本块。
            async for message_chunk, _metadata in stream:
                # 工具返回值也可能出现在 messages 流中；HTTP 输出只属于 AI 回复。
                if not isinstance(message_chunk, (AIMessage, AIMessageChunk)):
                    continue
                content = message_chunk.content
                if isinstance(content, str) and content:
                    output_parts.append(content)
                    await self._bridge.publish(run_id, "message", {"content": content})

            output = "".join(output_parts)
            await self._update(
                run_id,
                status=RunStatus.COMPLETED,
                output=output,
            )
            await self._bridge.publish(
                run_id,
                "status",
                {
                    "status": "completed",
                    "output": output,
                    "stop_reason": context.get("stop_reason"),
                    "token_usage": context.get("token_usage"),
                },
            )
        except asyncio.CancelledError:
            await self._update(run_id, status=RunStatus.CANCELLED)
            await self._bridge.publish(run_id, "status", {"status": "cancelled"})
            raise
        except Exception as exc:
            # 教学版本把异常转换成可查询的 failed 状态，避免后台任务静默失败。
            await self._update(
                run_id,
                status=RunStatus.FAILED,
                error=str(exc) or type(exc).__name__,
            )
            await self._bridge.publish(
                run_id,
                "status",
                {"status": "failed", "error": str(exc) or type(exc).__name__},
            )
        finally:
            # 无论成功、失败还是取消，消费者最终都能退出，而不会永久挂起。
            await self._bridge.publish_end(run_id)
            self._schedule_cleanup(run_id)

    async def _update(
        self,
        run_id: str,
        *,
        status: RunStatus,
        output: str | None = None,
        error: str | None = None,
    ) -> None:
        """在锁内原子更新 Run 的状态与结果。"""

        async with self._lock:
            snapshot = self._runs[run_id]
            snapshot.status = status
            snapshot.updated_at = datetime.now(UTC)
            snapshot.output = output
            snapshot.error = error

    @staticmethod
    def _extract_output(result: dict[str, Any]) -> str:
        """从 Agent State 的最后一条消息提取面向用户的回答。"""

        messages = result.get("messages", [])
        if not messages:
            return ""
        content = messages[-1].content
        return content if isinstance(content, str) else str(content)
