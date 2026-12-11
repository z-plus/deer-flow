from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol
from uuid import uuid4

from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, ToolMessage

from mini_deerflow.runtime.message_stream import (
    message_chunk_to_stream_payload,
    tool_message_to_stream_payload,
)
from mini_deerflow.streaming import StreamBridge

from mini_deerflow.streaming.base import StreamGap


# 定义运行时类，调用方需要提供异步方法
class AgentRuntime(Protocol):
    # 运行Agent时需要的最小异步方法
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
        stream_mode: str | list[str],
    ) -> AsyncIterator[Any]: ...


class RunStatus(StrEnum):
    """一次 Run 的生命周期状态。"""

    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class RunNotFoundError(RuntimeError):
    """请求的 Run 不存在时抛出。"""


@dataclass
class RunSnapshot:
    """可安全返回给调用方的快照"""

    run_id: str
    thread_id: str
    user_id: str
    status: RunStatus
    created_at: datetime
    updated_at: datetime
    error: str | None = None


class RunManager:
    """在单进程内管理异步 Agent Run。"""

    def __init__(
        self,
        agent: AgentRuntime,
        bridge: StreamBridge,
        stream_retention_seconds: float = 300,
    ):
        if stream_retention_seconds < 0:
            raise ValueError("事件保留时间不能小于 0")
        self._stream_retention_seconds = stream_retention_seconds
        # 回收任务必须保留强引用，并在关闭时取消和等待。
        self._cleanup_tasks: dict[str, asyncio.Task[None]] = {}
        self._expired_streams: set[str] = set()
        self._closing = False

        self._agent = agent
        # 运行快照, key 运行时id，每个运行的唯一id， value是快照
        self._runs: dict[str, RunSnapshot] = {}
        # 异步任务，key是运行时 run_id, value 是异步运行的任务
        self._tasks: dict[str, asyncio.Task[None]] = {}
        # 异步任务锁
        self._lock = asyncio.Lock()
        # StreamBridge 只传递事件，不负责 Run 状态和 Agent 执行。
        self._bridge = bridge

    async def create_run(
        self, *, thread_id: str, user_id: str, message: str
    ) -> RunSnapshot:
        """创建Run 并立刻返回快照"""

        # 用户消息不能为空
        if not message.strip():
            raise ValueError("message 不能为空")

        run_id = uuid4().hex
        now = datetime.now(UTC)
        # 快照信息，表示agent正在排队运行中
        snapshot = RunSnapshot(
            run_id=run_id,
            thread_id=thread_id,
            user_id=user_id,
            status=RunStatus.QUEUED,
            created_at=now,
            updated_at=now,
        )

        # 加锁
        async with self._lock:
            if self._closing:
                raise ValueError("RunManager 正在关闭，不能创建新 Run")
            # 记录快造信息
            self._runs[run_id] = snapshot
            task = asyncio.create_task(
                self._execute(run_id=run_id, message=message),
                name=f"mini-deerflow-run-{run_id}",
            )
            self._tasks[run_id] = task
            # 任务完成后清理 asyncio task, runsnapshot 继续保留提供查询
            task.add_done_callback(lambda _: self._tasks.pop(run_id, None))
        # 深度拷贝对象，返回副本，防止路由或其他调用方直接修改 Manager 内部对象。
        return replace(snapshot)

    async def get_run(self, run_id: str) -> RunSnapshot:
        """读取 Run 的最新快照。"""

        async with self._lock:
            snapshot = self._runs.get(run_id)
            if snapshot is None:
                raise RunNotFoundError(f"Run 不存在: {run_id}")
            return replace(snapshot)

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

    async def _execute(self, run_id: str, message: str) -> None:
        """在后台执行 Agent，并将成功或失败写回 Run 快照。"""
        context = {}

        try:
            # 开始执行任务，更新快照状态
            await self._update(run_id, status=RunStatus.RUNNING)
            # 更新状态需要推送一个更新事件
            await self._bridge.publish(
                run_id=run_id, event="status", data={"status": "running"}
            )
            snapshot = await self.get_run(run_id)
            # thread_id 同时进入 checkpoint 配置和业务 Context：前者用于恢复
            # 对话状态，后者供 Agent/中间件读取本次请求所属的用户与 thread。
            thread_config = {"configurable": {"thread_id": snapshot.thread_id}}
            print(message)
            context = {
                "thread_id": snapshot.thread_id,
                "user_id": snapshot.user_id,
            }
            stream = self._agent.astream(
                # create_agent() 的状态字段固定为 messages（复数）。
                input={"messages": [HumanMessage(content=message)]},
                config=thread_config,
                context=context,
                stream_mode=["messages", "values"],
            )
            # messages 模式返回 (消息块, 元数据)。
            final_message = None
            async for mode, chunk in stream:
                if mode == "values":
                    # 最终 State 包含中间件生成的降级消息和清理后的工具调用。
                    messages = chunk.get("messages", [])
                    final_message = (
                        messages[-1]
                        if messages and isinstance(messages[-1], AIMessage)
                        else None
                    )
                    continue
                message_chunk, _metadata = chunk
                if isinstance(message_chunk, (AIMessage, AIMessageChunk)):
                    # AI 事件包含正文、推理字段，以及模型发起的工具调用参数。
                    payload = message_chunk_to_stream_payload(message_chunk)
                    if payload:
                        await self._bridge.publish(run_id, "message", payload)
                elif isinstance(message_chunk, ToolMessage):
                    # ToolMessage 是工具真正执行后的结果，使用独立事件交给前端展示。
                    await self._bridge.publish(
                        run_id,
                        "tool",
                        tool_message_to_stream_payload(message_chunk),
                    )
            await self._update(run_id, status=RunStatus.COMPLETED)
            await self._bridge.publish(
                run_id,
                "status",
                {
                    "status": "completed",
                    "stop_reason": context.get("stop_reason"),
                    "token_usage": context.get("token_usage"),
                    "model_error": {
                        "reason": final_message.additional_kwargs.get("error_reason"),
                        "type": final_message.additional_kwargs.get("error_type"),
                    }
                    if final_message is not None
                    and final_message.additional_kwargs.get("deerflow_error_fallback")
                    else None,
                    "final_content": final_message.content
                    if final_message is not None
                    else None,
                },
            )

        except asyncio.CancelledError:
            # 取消不是普通失败。保留该异常，让上层关闭或后续取消逻辑处理。
            await self._update(run_id, status=RunStatus.CANCELLED)
            await self._bridge.publish(run_id, "status", {"status": "cancelled"})
            raise
        except Exception as exc:
            logging.error(exc)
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
            # 取消/异常可能绕过图的 after_agent；幂等补齐 Sandbox 引用释放。
            from mini_deerflow.sandbox.middleware import release_runtime_sandbox

            try:
                release_runtime_sandbox(context)
            except Exception:
                logging.exception("Sandbox 引用释放失败")

            # 无论成功、失败还是取消，消费者最终都能退出，而不会永久挂起。
            await self._bridge.publish_end(run_id)
            self._schedule_cleanup(run_id)

    async def _update(
        self,
        run_id: str,
        *,
        status: RunStatus,
        error: str | None = None,
    ) -> None:
        """在锁内原子更新 Run 的状态与结果。"""

        async with self._lock:
            snapshot = self._runs[run_id]
            snapshot.status = status
            snapshot.updated_at = datetime.now(UTC)
            snapshot.error = error

    # async def stream_create_run(self,
    #                      *,
    #                      thread_id: str,
    #                      user_id: str,
    #                      message: str) -> AsyncIterator[Any]:
    #     run_snapshot = await self.create_run(thread_id=thread_id, user_id=user_id, message=message)
    #     async for event in self.stream(run_snapshot.run_id, last_event_id=None):
    #         yield event

    async def stream(
        self, run_id: str, last_event_id: str | None = None
    ) -> AsyncIterator[Any]:
        await self.get_run(run_id)
        # 日志已回收时不能重新创建一个空流，否则订阅者会永久等待。
        if run_id in self._expired_streams:
            yield StreamGap(last_event_id, None, None)
            return
        async for event in self._bridge.subscribe(run_id, last_event_id=last_event_id):
            yield event

    async def cancel_run(self, run_id: str) -> RunSnapshot:
        """
        取消指定run_id的任务
        """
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
