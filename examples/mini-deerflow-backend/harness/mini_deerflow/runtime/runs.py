"""主 Run 的任务事件入口示例。

父 Run R 调用 task，子执行 E 的进度以 custom/data.type=task_* 发布。
RunManager 给父 context 注入 TaskEventPublisher(bridge, R)，父工具观察
子快照后发布 started/running/终态；数据库桥沿已有规则先落库再供 SSE 读取。
子循环不直接写父事件桥；子终态会在清理后、主 Run 的 status/end 之前提交。

Gateway 入口和独立图 custom writer 二选一，避免重复发送。图取消后可能
不再消费 astream，所以 Gateway 的取消收尾通过 Run 级入口发布终态。
子进度不拼到主回答，不再累计一次 Token，也不代表任务能跨进程恢复。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any, Protocol
from uuid import uuid4
from mini_deerflow.subagents.usage import finalize_usage
from mini_deerflow.subagents.events import (
    PUBLISHER_KEY,
    TaskEventPublisher,
    TASK_EVENT_TYPES,
)
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, ToolMessage

from mini_deerflow.runtime.message_stream import (
    message_chunk_to_stream_payload,
    tool_message_to_stream_payload,
)
from mini_deerflow.streaming import StreamBridge

from mini_deerflow.streaming.base import StreamGap
from .run_schemas import RunNotFoundError, RunSnapshot, RunStatus
from .run_store import MemoryRunStore, RunStore
from .cancellation import await_drained
from .approvals import APPROVAL_KEY, ApprovalService


class RunBusyError(ValueError):
    """同一线程有活跃 Run（含等待审批），不能并发改同一个 checkpoint。"""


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


class RunManager:
    """在单进程内管理异步 Agent Run。"""

    def __init__(
        self,
        agent: AgentRuntime,
        bridge: StreamBridge,
        stream_retention_seconds: float = 300,
        *,
        store: RunStore | None = None,
    ):
        if stream_retention_seconds < 0:
            raise ValueError("事件保留时间不能小于 0")
        self._stream_retention_seconds = stream_retention_seconds
        # 回收任务必须保留强引用，并在关闭时取消和等待。
        self._cleanup_tasks: dict[str, asyncio.Task[None]] = {}
        self._expired_streams: set[str] = set()
        self._closing = False

        self._agent = agent
        # Run 记录交给存储，Task 留在 Manager；不能把活跃任务写入 Store。
        # 使用 is None，避免自定义空 Store 的布尔值导致依赖被悄悄替换。
        self._store = MemoryRunStore() if store is None else store
        self._owns_store = store is None
        # 持久化记录可能来自上次进程，内存 Bridge 没有那些实时事件。
        self._local_run_ids: set[str] = set()
        # 进入完成提交阶段后不再接受取消抢占。标记在第一次 await 前设置，
        # cancel_run 与 _execute 在同一事件循环中据此确定谁先取得收尾权。
        self._finalizing: set[str] = set()
        # 异步任务，key是运行时 run_id, value 是异步运行的任务
        self._tasks: dict[str, asyncio.Task[None]] = {}
        # 异步任务锁
        self._lock = asyncio.Lock()
        # StreamBridge 只传递事件，不负责 Run 状态和 Agent 执行。
        self._bridge = bridge
        self._active_threads = {}
        self.approvals = ApprovalService(
            bridge, self._approval_status, self._accepting_approval
        )

    def _accepting_approval(self, run_id):
        # 判断能否发送审批请求
        # 任务存在、任务未结束、任务未取消、任务未关闭、run_id不在收尾阶段
        task = self._tasks.get(run_id)
        return bool(
            task
            and not task.done()
            and not task.cancelling()
            and not self._closing
            and run_id not in self._finalizing
        )

    async def _approval_status(self, run_id, status):
        if not self._accepting_approval(run_id):
            raise asyncio.CancelledError
        await self._update(run_id, status=status)
        await self._bridge.publish(run_id, "status", {"status": status.value})

    async def create_run(
        self,
        *,
        thread_id: str,
        user_id: str,
        message: str,
        approval_mode: str = "request",
    ) -> RunSnapshot:
        """创建Run 并立刻返回快照"""

        # 用户消息不能为空
        if not message.strip():
            raise ValueError("message 不能为空")
        if approval_mode not in {"request", "auto"}:
            raise ValueError("approval_mode 必须为 request 或 auto")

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
            key = (user_id, thread_id)
            active_id = self._active_threads.get(key)
            if active_id and self.is_run_active(active_id):
                raise RunBusyError("当前会话仍在执行或等待审批，请先完成或停止")
            # 先等待登记成功，再启动任务：查询与后台执行都必须能看见
            # queued 记录。这里没有跨存储与 Task 的持久化原子事务；
            # 未来不能仅凭本顺序宣称进程崩溃后任务可以自动恢复。
            await self._store.create_run(snapshot, message=message)
            self._local_run_ids.add(run_id)
            handle = self.approvals.register(run_id, user_id, approval_mode)
            task = asyncio.create_task(
                self._execute(
                    run_id=run_id,
                    message=message,
                    approval_mode=approval_mode,
                    approval_handle=handle,
                ),
                name=f"mini-deerflow-run-{run_id}",
            )
            self._tasks[run_id] = task
            self._active_threads[key] = run_id

            # 任务完成后清理 asyncio task, runsnapshot 继续保留提供查询
            def finished(_):
                self._tasks.pop(run_id, None)
                if self._active_threads.get(key) == run_id:
                    self._active_threads.pop(key, None)

            task.add_done_callback(finished)
        # put 已复制数据，本地 snapshot 不再与 Store 内部对象共享。
        return snapshot

    async def get_run(self, run_id: str, *, user_id: str | None = None) -> RunSnapshot:
        """读取 Run 的最新快照。"""

        # Store 负责自己的读取一致性与副本隔离，无需再拿任务注册锁。
        snapshot = await self._store.get(run_id, user_id=user_id)
        if snapshot is None:
            raise RunNotFoundError(f"Run 不存在: {run_id}")
        return snapshot

    async def aclose(self) -> None:
        """取消仍在执行的后台任务，用于应用关闭。"""

        # put 未来可能真正让出事件循环。关闭必须与“登记记录并保存 Task”
        # 使用同一把锁，否则可能先关 Store，再出现一个刚登记完成的新 Task。
        # 只在锁内设置标记和复制 ID；取消/等待任务放到锁外，避免死锁。
        async with self._lock:
            self._closing = True
            run_ids = list(self._tasks)
        # 复用公开取消方法，让尚未启动的任务也能进入 cancelled 终态。
        for run_id in run_ids:
            await self.cancel_run(run_id)
        tasks = list(self._cleanup_tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._cleanup_tasks.clear()
        # 谁创建谁关闭。Gateway 注入的共享 Store 由 Gateway 在排空后关，
        # 独立脚本未注入时，由 Manager 关闭自己的默认 Store。
        if self._owns_store:
            await self._store.aclose()

    def _schedule_cleanup(self, run_id: str) -> None:
        """每个 Run 只安排一次延迟回收，保留短暂的断线续传窗口。"""

        if (
            self._closing
            or getattr(self._bridge, "durable", False)
            or run_id in self._cleanup_tasks
        ):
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

    async def _execute(
        self, run_id: str, message: str, approval_mode="request", approval_handle=None
    ) -> None:
        """在后台执行 Agent，并将成功或失败写回 Run 快照。"""

        context = {}
        try:
            # 开始执行任务，更新快照状态
            await self._update(run_id, status=RunStatus.RUNNING)
            # 更新状态需要推送一个更新事件
            await self._bridge.publish(
                run_id=run_id,
                event="status",
                data={"status": "running", "approval_mode": approval_mode},
            )
            snapshot = await self.get_run(run_id)
            # thread_id 同时进入 checkpoint 配置和业务 Context：前者用于恢复
            # 对话状态，后者供 Agent/中间件读取本次请求所属的用户与 thread。
            thread_config = {"configurable": {"thread_id": snapshot.thread_id}}
            context = {
                "thread_id": snapshot.thread_id,
                "user_id": snapshot.user_id,
                PUBLISHER_KEY: TaskEventPublisher(self._bridge, run_id),
                "approval_mode": approval_mode,
                APPROVAL_KEY: approval_handle,
            }
            stream = self._agent.astream(
                # create_agent() 的状态字段固定为 messages（复数）。
                input={"messages": [HumanMessage(content=message)]},
                config=thread_config,
                context=context,
                stream_mode=["messages", "values", "custom"],
            )
            # messages 模式返回 (消息块, 元数据)。
            final_message = None
            async for mode, chunk in stream:
                if mode == "custom":
                    # 嵌入图可自行使用 custom writer。Gateway task 已通过
                    # Run 级入口直接发布，二选一，不能从两条通道重复发送。
                    if (
                        isinstance(chunk, dict)
                        and chunk.get("type") in TASK_EVENT_TYPES
                    ):
                        await self._bridge.publish(
                            run_id, "custom", {**chunk, "run_id": run_id}
                        )
                    continue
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
            self._finalizing.add(run_id)

            async def complete():
                # 通常由消息回填完成计数；若已有终态收据但图未归因，补齐
                # 已发生消费。收据按执行 UUID 去重，不与已计入消息重复相加。
                finalize_usage(context)
                await self._update(run_id, status=RunStatus.COMPLETED)
                await self._bridge.publish(
                    run_id,
                    "status",
                    {
                        "status": "completed",
                        "stop_reason": context.get("stop_reason"),
                        "token_usage": context.get("token_usage"),
                        "model_error": {
                            "reason": final_message.additional_kwargs.get(
                                "error_reason"
                            ),
                            "type": final_message.additional_kwargs.get("error_type"),
                        }
                        if final_message is not None
                        and final_message.additional_kwargs.get(
                            "deerflow_error_fallback"
                        )
                        else None,
                        "final_content": final_message.content
                        if final_message is not None
                        else None,
                    },
                )

            # 状态提交与完成事件组成不可被取消打断的本进程收尾阶段。
            # 这不是跨数据库事务；存储故障仍需独立处理，不能盲目重试事件。
            await await_drained(complete())

        except asyncio.CancelledError:
            # 取消不是普通失败。保留该异常，让上层关闭或后续取消逻辑处理。
            snapshot = await self.get_run(run_id)
            if snapshot.status in (
                RunStatus.QUEUED,
                RunStatus.RUNNING,
                RunStatus.WAITING_APPROVAL,
            ):
                await self._update(run_id, status=RunStatus.CANCELLED)
                await self._bridge.publish(
                    run_id,
                    "status",
                    {"status": "cancelled", "token_usage": finalize_usage(context)},
                )
            raise
        except Exception as exc:
            logging.error(exc)
            # 教学版本把异常转换成可查询的 failed 状态，避免后台任务静默失败。
            snapshot = await self.get_run(run_id)
            if snapshot.status in (
                RunStatus.QUEUED,
                RunStatus.RUNNING,
                RunStatus.WAITING_APPROVAL,
            ):
                await self._update(
                    run_id,
                    status=RunStatus.FAILED,
                    error=str(exc) or type(exc).__name__,
                )
                await self._bridge.publish(
                    run_id,
                    "status",
                    {
                        "status": "failed",
                        "error": str(exc) or type(exc).__name__,
                        "token_usage": finalize_usage(context),
                    },
                )
        finally:
            await await_drained(self.approvals.close_run(run_id))
            # 取消/异常可能绕过图的 after_agent；幂等补齐 Sandbox 引用释放。
            from mini_deerflow.middleware.sandbox_middleware import (
                release_runtime_sandbox,
            )

            try:
                release_runtime_sandbox(context)
            except Exception:
                logging.exception("Sandbox 引用释放失败")
            # 工具与 Sandbox 已收尾，此时允许下一轮；必须先于 end 发布，
            # 否则消费者收到 end 立即发送下一轮时，旧 Task 尚未 done 会误报忙碌。
            # done 回调还会核对 run_id，不会删除下一轮刚登记的占位。
            key = (snapshot.user_id, snapshot.thread_id)
            if self._active_threads.get(key) == run_id:
                self._active_threads.pop(key, None)
            # 无论成功、失败还是取消，消费者最终都能退出，而不会永久挂起。
            try:
                await await_drained(self._bridge.publish_end(run_id))
            finally:
                self._finalizing.discard(run_id)
                self._schedule_cleanup(run_id)

    async def _update(
        self,
        run_id: str,
        *,
        status: RunStatus,
        error: str | None = None,
    ) -> None:
        """等待存储完成更新；不存在时抛业务异常，不发布虚假的成功状态。"""
        updated = await self._store.update_status(run_id, status, error=error)
        if updated is False:
            raise RunNotFoundError(f"Run 不存在: {run_id}")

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
        # 数据库桥可以重放已结束历史；旧进程中断且没有 END 的运行不再
        # 等待一个不存在的生产者。投影保留历史状态，不冒充自动续跑。
        if getattr(self._bridge, "durable", False):
            async for event in self._bridge.subscribe(
                run_id,
                last_event_id=last_event_id,
                finished=not self.is_run_active(run_id),
            ):
                yield event
            return
        # 日志已回收时不能重新创建一个空流，否则订阅者会永久等待。
        if run_id in self._expired_streams or run_id not in self._local_run_ids:
            yield StreamGap(last_event_id, None, None)
            return
        async for event in self._bridge.subscribe(run_id, last_event_id=last_event_id):
            yield event

    async def cancel_run(self, run_id: str) -> RunSnapshot:
        """
        取消指定run_id的任务
        """
        initial = await self.get_run(run_id)
        task = self._tasks.get(run_id)

        if task is None and run_id not in self._local_run_ids:
            snapshot = await self.get_run(run_id)
            if snapshot.status in (
                RunStatus.QUEUED,
                RunStatus.RUNNING,
                RunStatus.WAITING_APPROVAL,
            ):
                raise ValueError("历史执行不由当前进程持有，不能将修改记录冒充取消任务")

        if task is not None and not task.done():
            # 同时到达的多个取消请求只发送一次取消信号，避免打断清理代码。
            if (
                initial.status
                in (RunStatus.QUEUED, RunStatus.RUNNING, RunStatus.WAITING_APPROVAL)
                and run_id not in self._finalizing
                and not task.cancelling()
            ):
                task.cancel()

        # 先直接发取消信号，再创建受保护的收尾任务，避免为了 shield 而
        # 先让出调度机会，导致原本尚未开始的 Agent 提前执行产生副作用。
        # HTTP 断开也必须等 cancelled/END 补写完成，不能遗留 queued 记录。
        return await await_drained(self._finish_cancel(run_id, task))

    async def _finish_cancel(self, run_id: str, task) -> RunSnapshot:
        if task is not None and not task.done():
            await asyncio.gather(task, return_exceptions=True)

        # 协程开始之前就被取消时，其内部 except/finally 都不会执行。
        # 此处补齐终态与 END；已完成或失败的 Run 不会被覆盖。
        snapshot = await self.get_run(run_id)
        if snapshot.status in (
            RunStatus.QUEUED,
            RunStatus.RUNNING,
            RunStatus.WAITING_APPROVAL,
        ):
            await self._update(run_id, status=RunStatus.CANCELLED)
            await self._bridge.publish(run_id, "status", {"status": "cancelled"})
            await self._bridge.publish_end(run_id)
        if run_id not in self._expired_streams:
            self._schedule_cleanup(run_id)

        await await_drained(self.approvals.close_run(run_id))
        return await self.get_run(run_id)

    def is_run_active(self, run_id: str) -> bool:
        """只报告当前进程确实持有且未结束的任务，不以数据库 running 代替。"""
        task = self._tasks.get(run_id)
        return task is not None and not task.done()

    async def get_run_activity(self, run_id: str) -> bool:
        # 查询页面可能在数据库提交后、Task 登记前读到 queued 记录。
        # 与 create_run 使用同一登记锁，等待这个窗口结束后再判断是否中断。
        async with self._lock:
            return self.is_run_active(run_id)
