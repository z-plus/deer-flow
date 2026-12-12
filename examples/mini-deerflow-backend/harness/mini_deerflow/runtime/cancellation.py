"""等待关键收尾真正结束，再传播外层取消；不强杀线程或回滚副作用。"""

import asyncio


async def await_drained(awaitable):
    # ensure_future 同时接受协程与 gather 返回的 Future。保留强引用，
    # shield 只阻断外层取消传入子任务；显式循环才负责等待清理完成。
    task = asyncio.ensure_future(awaitable)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled():
            task.exception()
        raise

