"""数据库事件存储与实时订阅适配。每条输出先提交，再供 SSE/刷新回看。

持久化日志是事实来源，等待采用短轮询；不把客户端消费当成保存触发器。
生产还具有 Redis 传输与 callback journal，本实现只覆盖本教学 SSE 契约。
"""

import asyncio
import re
import time

from .base import StreamBridge, StreamEvent, END_SENTINEL, HEARTBEAT_SENTINEL


class DatabaseStreamBridge(StreamBridge):
    durable = True

    def __init__(self, store):
        super().__init__()
        self._store = store
        self._closed = False

    async def publish(self, run_id, event, data):
        await self._store.append_event(run_id, event, data)

    async def publish_end(self, run_id):
        await self._store.append_event(run_id, "end", {})

    async def subscribe(
        self, run_id, *, last_event_id=None, heartbeat_interval=None, finished=False
    ):
        match = re.fullmatch(r"db-([0-9]+)", last_event_id or "")
        after = int(match.group(1)) if match and len(match.group(1)) <= 18 else 0
        heartbeat = self._resolve_heartbeat_interval(heartbeat_interval)
        last = time.monotonic()
        while not self._closed:
            rows = await self._store.events(run_id, after=after)
            for row in rows:
                after = row["seq"]
                if row["event"] == "end":
                    yield END_SENTINEL
                    return
                yield StreamEvent(row["id"], row["event"], row["data"])
                last = time.monotonic()
            if not rows:
                if finished:
                    yield END_SENTINEL
                    return
                if time.monotonic() - last >= heartbeat:
                    yield HEARTBEAT_SENTINEL
                    last = time.monotonic()
                # await sleep 是可取消等待，不阻塞其他请求；无需创建线程。
                await asyncio.sleep(0.2)

    async def cleanup(self, run_id, *, delay=0):
        # 原 Manager 的延迟清理只适用于内存窗口，不删除持久化历史。
        pass

    async def close(self):
        self._closed = True
