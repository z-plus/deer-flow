"""RunStore 契约与真实 Manager 闭环；使用假 Agent，不请求模型服务。"""

import asyncio
from datetime import UTC, datetime

import pytest

from mini_deerflow.runtime import RunManager, RunNotFoundError, RunSnapshot, RunStatus
from mini_deerflow.runtime.run_store import MemoryRunStore, RunStore
from mini_deerflow.streaming import MemoryStreamBridge


def snapshot():
    now = datetime.now(UTC)
    return RunSnapshot("r", "t", "u", RunStatus.QUEUED, now, now)


def test_memory_copies_records_and_reports_missing_updates():
    async def run():
        store = MemoryRunStore()
        source = snapshot()
        await store.put(source)
        source.user_id = "changed"
        first = await store.get("r", user_id="u")
        assert first is not None
        first.error = "changed outside"
        assert (await store.get("r")).error is None
        assert await store.get("r", user_id="other") is None
        assert await store.get("missing") is None
        assert await store.update_status("missing", RunStatus.FAILED) is False
        assert await store.update_status("r", RunStatus.FAILED, error="failure") is True
        updated = await store.get("r")
        assert updated.status == RunStatus.FAILED and updated.error == "failure"
        assert updated.updated_at >= updated.created_at
        await store.aclose()

    asyncio.run(run())


class RecordingStore(MemoryRunStore):
    def __init__(self):
        super().__init__()
        self.writes = []
        self.closed = False

    async def put(self, snapshot):
        self.writes.append(snapshot.status)
        await super().put(snapshot)

    async def update_status(self, run_id, status, *, error=None):
        self.writes.append(status)
        return await super().update_status(run_id, status, error=error)

    async def aclose(self):
        self.closed = True


@pytest.mark.parametrize("failure", [False, True])
def test_manager_uses_injected_store_for_success_and_failure(failure):
    class Agent:
        async def astream(self, *args, **kwargs):
            if failure:
                raise RuntimeError("fake failure")
            yield "values", {"messages": []}

    async def run():
        store, bridge = RecordingStore(), MemoryStreamBridge()
        manager = RunManager(Agent(), bridge, store=store)
        try:
            created = await manager.create_run(
                thread_id="t", user_id="u", message="question"
            )
            await asyncio.gather(*list(manager._tasks.values()))
            expected = RunStatus.FAILED if failure else RunStatus.COMPLETED
            assert (await manager.get_run(created.run_id)).status == expected
            assert store.writes == [RunStatus.QUEUED, RunStatus.RUNNING, expected]
            assert not hasattr(manager, "_runs")
            with pytest.raises(RunNotFoundError):
                await manager.get_run("missing")
        finally:
            await manager.aclose()
            assert not store.closed  # 注入者拥有 Store，Manager 不能越权关闭。
            await store.aclose()
            await bridge.close()

    asyncio.run(run())


def test_cancellation_and_shutdown_write_terminal_state_before_store_close():
    class Agent:
        async def astream(self, *args, **kwargs):
            await asyncio.Event().wait()
            yield "values", {}

    async def run():
        store, bridge = RecordingStore(), MemoryStreamBridge()
        manager = RunManager(Agent(), bridge, store=store)
        created = await manager.create_run(
            thread_id="t", user_id="u", message="question"
        )
        # 在 Task 开始之前立即取消，验证取消接口的补齐路径也经过 Store。
        cancelled = await manager.cancel_run(created.run_id)
        assert cancelled.status == RunStatus.CANCELLED
        active = await manager.create_run(
            thread_id="t2", user_id="u", message="question"
        )
        await asyncio.sleep(0)  # 让任务进入运行态，关闭时覆盖执行中取消路径。
        await manager.aclose()
        assert (await store.get(active.run_id)).status == RunStatus.CANCELLED
        assert not store.closed
        await store.aclose()
        await bridge.close()

    asyncio.run(run())


def test_registration_failure_does_not_start_task():
    class BrokenStore(RecordingStore):
        async def put(self, snapshot):
            raise OSError("storage unavailable")

    async def run():
        store, bridge = BrokenStore(), MemoryStreamBridge()
        manager = RunManager(object(), bridge, store=store)
        with pytest.raises(OSError, match="storage unavailable"):
            await manager.create_run(thread_id="t", user_id="u", message="question")
        assert not manager._tasks
        await manager.aclose()
        await store.aclose()
        await bridge.close()

    asyncio.run(run())


def test_default_store_and_missing_update_contract(monkeypatch):
    from mini_deerflow.runtime import runs

    store = RecordingStore()
    monkeypatch.setattr(runs, "MemoryRunStore", lambda: store)

    async def run():
        bridge = MemoryStreamBridge()
        manager = RunManager(object(), bridge)
        assert isinstance(manager._store, RunStore)
        with pytest.raises(RunNotFoundError):
            await manager._update("missing", status=RunStatus.RUNNING)
        await manager.aclose()
        assert store.closed
        await bridge.close()

    asyncio.run(run())


def test_shutdown_waits_for_inflight_registration():
    class SlowStore(RecordingStore):
        async def put(self, snapshot):
            entered.set()
            await proceed.wait()
            await super().put(snapshot)

    class Agent:
        async def astream(self, *args, **kwargs):
            await asyncio.Event().wait()
            yield "values", {}

    async def run():
        nonlocal entered, proceed
        entered, proceed = asyncio.Event(), asyncio.Event()
        store, bridge = SlowStore(), MemoryStreamBridge()
        manager = RunManager(Agent(), bridge, store=store)
        creating = asyncio.create_task(
            manager.create_run(thread_id="t", user_id="u", message="question")
        )
        await entered.wait()
        closing = asyncio.create_task(manager.aclose())
        await asyncio.sleep(0)
        assert not closing.done()
        proceed.set()
        created = await creating
        await closing
        assert (await store.get(created.run_id)).status == RunStatus.CANCELLED
        assert not manager._tasks
        with pytest.raises(ValueError, match="关闭"):
            await manager.create_run(thread_id="t", user_id="u", message="late")
        await store.aclose()
        await bridge.close()

    entered = proceed = None
    asyncio.run(run())
