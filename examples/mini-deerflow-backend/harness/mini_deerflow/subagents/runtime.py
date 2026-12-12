"""普通委派的生命周期所有者：一个隔离循环，多个受限子执行。

参照生产 executor 的隔离后台执行语义；本课不含持久批处理服务。
Future 是跨线程完成通知；asyncio.Task 只在所属子循环创建、取消和等待。
不要 cancel concurrent Future：它可能提前变成 done，但子协程还没清理完。
"""

import asyncio
from contextvars import Context
from concurrent.futures import Future
from dataclasses import dataclass, field
from threading import RLock, Thread

from langgraph.errors import GraphBubbleUp

from mini_deerflow.runtime.cancellation import await_drained
from mini_deerflow.subagents.executor import SubagentResult, SubagentStatus


@dataclass
class Execution:
    result: SubagentResult
    done: Future = field(default_factory=Future)
    task: asyncio.Task | None = None
    started: bool = False
    cancel_requested: bool = False


class SubagentRuntime:
    def __init__(self, max_concurrent=2):
        self.maximum = max_concurrent
        self._lock = RLock()
        self._active = {}
        self._loop = None
        self._thread = None
        self._closed = False
        self._stop_lock = asyncio.Lock()

    @property
    def active_count(self):
        with self._lock:
            return len(self._active)

    def _boot(self, ready):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        # Semaphore 属于隔离循环，不与 Gateway 循环跨线程共享。
        # 创建并发控制器，最多陨星 maximum个子Agent同时运行
        self._capacity = asyncio.Semaphore(self.maximum)
        #  安排一个稍后执行的回调
        loop.call_soon(ready.set_result, None)
        try:
            loop.run_forever()
        finally:
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.run_until_complete(loop.shutdown_default_executor())
            loop.close()

    async def start(self):
        with self._lock:
            if self._closed:
                raise RuntimeError("SubagentRuntime 已关闭，不能重新启动")
            if self._thread is not None:
                raise RuntimeError("SubagentRuntime 不能重复启动")
            ready = Future()
            self._thread = Thread(
                target=self._boot, args=(ready,), name="mini-subagents", daemon=True
            )
            self._thread.start()
        # wrap_future 把线程通知桥接成当前循环可 await 的对象；shield 防止
        # 取消污染通知。启动取消时先关闭已创建循环，再把取消交还 lifespan。
        try:
            await await_drained(asyncio.wrap_future(ready))
        except BaseException:
            await await_drained(self.stop())
            raise

    def submit(self, executor, prompt, context, skill_context, external_task_id):
        with self._lock:
            if self._closed or self._loop is None or not self._loop.is_running():
                raise RuntimeError("子任务运行时未启动或已停止接收任务")
            execution = Execution(SubagentResult(external_task_id=external_task_id))
            self._active[execution.result.task_id] = execution

            def schedule():
                execution.task = self._loop.create_task(
                    self._run(execution, executor, prompt, context, skill_context)
                )

            # 仅向所属循环提交回调；这里不在 Gateway 线程创建子 asyncio.Task。
            # 新 contextvars 上下文避免把父图回调/流写入器带入另一事件循环。
            # 需要的业务身份和技能引用已作为显式参数传入。
            self._loop.call_soon_threadsafe(schedule, context=Context())
            return execution

    async def _run(self, execution, executor, prompt, context, skill_context):
        execution.started = True
        result = execution.result
        failure = None
        try:
            if execution.cancel_requested:
                raise asyncio.CancelledError

            async def work():
                async with self._capacity:
                    result.status = SubagentStatus.RUNNING
                    return await executor.run(prompt, context, skill_context, result)

            # wait_for 的超时会取消 work，并等待其 finally 清理，不会强杀线程。
            # 本课总超时包含等待容量的时间；独立于模型业务轮次上限。
            status, error = await asyncio.wait_for(
                work(), timeout=executor.config.subagents.timeout_seconds
            )
            result.finish(status, error=error)
        except TimeoutError:
            result.finish(SubagentStatus.TIMED_OUT, error="子任务超时，已等待清理结束")
        except asyncio.CancelledError:
            result.finish(SubagentStatus.CANCELLED, error="子任务已取消并完成清理")
        except GraphBubbleUp as exc:
            # interrupt 等框架控制信号不能伪装为普通工具失败。
            result.finish(SubagentStatus.FAILED, error="子图控制信号向父图传播")
            failure = exc
        except Exception as exc:
            result.finish(SubagentStatus.FAILED, error=f"{type(exc).__name__}: {exc}")
        finally:
            with self._lock:
                self._active.pop(result.task_id, None)
                # 只有所有执行/清理代码结束后才发完成通知，父 Run 才能收尾。
                if failure is None:
                    execution.done.set_result(result)
                else:
                    execution.done.set_exception(failure)

    def cancel(self, execution):
        with self._lock:
            if execution.done.done() or execution.cancel_requested:
                return
            execution.cancel_requested = True

            def signal():
                # 尚未运行的协程不能直接 cancel，否则其 finally 根本不会执行。
                if (
                    execution.started
                    and execution.task is not None
                    and not execution.task.done()
                ):
                    execution.task.cancel()

            self._loop.call_soon_threadsafe(signal)

    async def wait(self, execution):
        future = asyncio.wrap_future(execution.done)
        try:
            # shield 阻止父取消把跨线程 Future 提前置为 cancelled。
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            self.cancel(execution)
            # 顺序：父取消 → 子循环发取消 → 排空子 finally → 传播父取消。
            # 重复 cancel 也不允许跳过排空；不把取消转换成成功 ToolMessage。
            try:
                await await_drained(future)
            except (asyncio.CancelledError, Exception):
                pass
            raise

    async def stop(self):
        # stop 本身也被保护：调用方取消后仍先 join 子循环线程再传播取消。
        await await_drained(self._stop())

    async def _stop(self):
        async with self._stop_lock:
            with self._lock:
                self._closed = True
                active = list(self._active.values())
            for execution in active:
                self.cancel(execution)
            if active:
                await asyncio.gather(
                    *(asyncio.wrap_future(e.done) for e in active),
                    return_exceptions=True,
                )
            if self._thread is not None and self._thread.is_alive():
                self._loop.call_soon_threadsafe(self._loop.stop)
                # join 是阻塞操作，放在线程池；本协程已被外层排空保护。
                await asyncio.to_thread(self._thread.join)
