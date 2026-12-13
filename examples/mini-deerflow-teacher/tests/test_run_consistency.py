"""用 Event 固定竞争顺序，避免仅靠 sleep 猜测完成/取消与历史读取时机。"""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest

from mini_deerflow.runtime import RunManager, RunStatus


@pytest.mark.parametrize("cancel_request", [False, True])
def test_completion_is_not_overwritten_by_cancel(cancel_request):
    class Agent:
        async def astream(self, *args, **kwargs):
            yield "values", {"messages": []}

    class Bridge:
        def __init__(self):
            self.entered, self.proceed = asyncio.Event(), asyncio.Event()
            self.events = []

        async def publish(self, run_id, event, data):
            if data.get("status") == "completed":
                self.entered.set()
                await self.proceed.wait()
            self.events.append((event, data))

        async def publish_end(self, run_id):
            self.events.append(("end", {}))

        async def cleanup(self, *args, **kwargs):
            pass

    async def run():
        bridge = Bridge()
        manager = RunManager(Agent(), bridge)
        created = await manager.create_run(
            thread_id="t", user_id="u", message="question"
        )
        await bridge.entered.wait()
        assert (await manager.get_run(created.run_id)).status == RunStatus.COMPLETED
        request = asyncio.create_task(manager.cancel_run(created.run_id))
        await asyncio.sleep(0)
        if cancel_request:
            request.cancel()  # 模拟 HTTP 取消请求断开，不能传染正在写完成事件的任务。
        await asyncio.sleep(0)
        bridge.proceed.set()
        if cancel_request:
            with pytest.raises(asyncio.CancelledError):
                await request
        else:
            assert (await request).status == RunStatus.COMPLETED
        assert (await manager.get_run(created.run_id)).status == RunStatus.COMPLETED
        assert [
            data["status"] for event, data in bridge.events if event == "status"
        ] == ["running", "completed"]
        assert bridge.events[-1][0] == "end"
        assert not manager._finalizing
        await manager.aclose()

    asyncio.run(run())


def test_history_refresh_during_completion_uses_terminal_evidence():
    from importlib import import_module

    # 与实际服务器一致，先从 Gateway 应用入口完成模块组装。
    import_module("app.gateway.app")
    from app.routers.threads import get_thread
    from mini_deerflow.persistence.config import DatabaseConfig
    from mini_deerflow.persistence.provider import open_storage
    from mini_deerflow.streaming.database import DatabaseStreamBridge

    async def run(root):
        started, finish = asyncio.Event(), asyncio.Event()

        class Agent:
            async def astream(self, *args, **kwargs):
                started.set()
                await finish.wait()
                yield "values", {"messages": []}

        async with open_storage(
            DatabaseConfig(backend="sqlite", sqlite_dir=root)
        ) as storage:
            bridge = DatabaseStreamBridge(storage.conversations)
            manager = RunManager(Agent(), bridge, store=storage.run_store)
            created = await manager.create_run(
                thread_id="t", user_id="u", message="question"
            )
            await started.wait()
            entered, proceed = asyncio.Event(), asyncio.Event()
            original = storage.conversations.events

            async def gated_events(*args, **kwargs):
                entered.set()
                await proceed.wait()
                return await original(*args, **kwargs)

            storage.conversations.events = gated_events
            request = SimpleNamespace(
                state=SimpleNamespace(user=SimpleNamespace(id="u")),
                app=SimpleNamespace(
                    state=SimpleNamespace(
                        conversation_store=storage.conversations, run_manager=manager
                    )
                ),
            )
            reading = asyncio.create_task(get_thread("t", request))
            await entered.wait()  # detail 已读 running，但还没读事件。
            assert (await manager.get_run(created.run_id)).status == RunStatus.RUNNING
            finish.set()
            await asyncio.gather(*list(manager._tasks.values()))
            proceed.set()
            reply = (await reading)["messages"][-1]
            assert reply["status"] == "completed"
            assert not reply.get("interrupted", False)
            assert not reply["live"]
            assert any(
                e["event"] == "status" and e["data"].get("status") == "completed"
                for e in reply["storedEvents"]
            )
            await manager.aclose()
            await bridge.close()

    with TemporaryDirectory(
        prefix=".consistency-", dir=Path(__file__).resolve().parents[3]
    ) as root:
        asyncio.run(run(root))


def test_queued_cancellation_does_not_start_agent():
    from mini_deerflow.streaming import MemoryStreamBridge

    called = []

    class Agent:
        async def astream(self, *args, **kwargs):
            called.append(True)
            yield "values", {"messages": []}

    async def run():
        bridge = MemoryStreamBridge()
        manager = RunManager(Agent(), bridge)
        created = await manager.create_run(
            thread_id="t", user_id="u", message="question"
        )
        assert (await manager.cancel_run(created.run_id)).status == RunStatus.CANCELLED
        assert not called
        await manager.aclose()
        await bridge.close()

    asyncio.run(run())
