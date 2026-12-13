"""验证真实 lifespan 的关闭顺序、部分启动失败及重复取消排空。"""

import asyncio
from contextlib import asynccontextmanager
from importlib import import_module
from types import SimpleNamespace

import pytest
from fastapi import FastAPI

from mini_deerflow.config import load_config
from pathlib import Path


@pytest.fixture(autouse=True)
def template_config(monkeypatch):
    import mini_deerflow.config as config

    monkeypatch.setattr(
        config,
        "DEFAULT_CONFIG_PATH",
        Path(__file__).resolve().parents[1] / "config.example.yaml",
    )


def install_resources(monkeypatch, *, fail=None, enabled=True, gate=None):
    gateway = import_module("app.gateway.app")
    config = load_config()
    config.subagents.enabled = enabled
    events = []

    @asynccontextmanager
    async def storage(_):
        events.append("storage.open")
        try:
            yield SimpleNamespace(
                checkpointer=None, run_store=object(), conversations=None
            )
        finally:
            events.append("storage.close")

    class Bridge:
        async def close(self):
            events.append("bridge.close")

    class Subagents:
        def __init__(self, *args):
            pass

        async def start(self):
            events.append("subagents.start")
            if fail == "start":
                raise ValueError("partial startup")

        async def stop(self):
            events.append("subagents.stop")

    class Manager:
        def __init__(self, *args, **kwargs):
            pass

        async def aclose(self):
            if gate is not None:
                events.append("manager.waiting")
                await gate.wait()
            events.append("manager.close")
            if fail == "close":
                raise ValueError("close failed")

    def agent(**kwargs):
        if fail == "agent":
            raise ValueError("agent assembly failed")
        return object()

    monkeypatch.setattr(gateway, "load_config", lambda: config)
    monkeypatch.setattr(gateway, "open_storage", storage)
    monkeypatch.setattr(gateway, "MemoryStreamBridge", Bridge)
    monkeypatch.setattr(gateway, "get_sandbox_provider", lambda _: object())
    monkeypatch.setattr(
        gateway, "shutdown_sandbox_provider", lambda: events.append("provider.close")
    )
    monkeypatch.setattr(gateway, "create_chat_model", lambda **kwargs: object())
    monkeypatch.setattr(gateway, "SubagentRuntime", Subagents)
    monkeypatch.setattr(gateway, "create_task_tool", lambda **kwargs: object())
    monkeypatch.setattr(gateway, "make_lead_agent", agent)
    monkeypatch.setattr(gateway, "ReloadingAgentRuntime", lambda **kwargs: object())
    monkeypatch.setattr(gateway, "RunManager", Manager)
    return gateway, events


@pytest.mark.parametrize("ending", ["normal", "start", "agent", "close", "disabled"])
def test_exit_order_and_partial_startup(monkeypatch, ending):
    gateway, events = install_resources(
        monkeypatch, fail=ending, enabled=ending != "disabled"
    )

    async def run():
        async with gateway.lifespan(FastAPI()):
            events.append("serving")

    if ending in {"start", "agent", "close"}:
        with pytest.raises(ValueError):
            asyncio.run(run())
    else:
        asyncio.run(run())
    closed = [event for event in events if event.endswith((".close", ".stop"))]
    expected = ["provider.close", "bridge.close", "storage.close"]
    if ending != "disabled":
        expected.insert(0, "subagents.stop")
    if ending in {"normal", "close", "disabled"}:
        expected.insert(0, "manager.close")
    assert closed == expected
    if ending in {"start", "agent"}:
        assert "serving" not in events


@pytest.mark.parametrize("discovery_fails", [False, True])
def test_mcp_closes_after_executions_before_provider(monkeypatch, discovery_fails):
    gateway, events = install_resources(monkeypatch)

    class MCP:
        def __init__(self, *args):
            pass

        async def discover(self, tools):
            events.append("mcp.discover")
            if discovery_fails:
                raise ValueError("discovery failed")
            return []

        async def aclose(self):
            events.append("mcp.close")

    monkeypatch.setattr(gateway, "MCPRuntime", MCP)

    async def run():
        async with gateway.lifespan(FastAPI()):
            pass

    if discovery_fails:
        with pytest.raises(ValueError, match="discovery failed"):
            asyncio.run(run())
    else:
        asyncio.run(run())
    closed = [event for event in events if event.endswith((".close", ".stop"))]
    assert closed == (
        ["manager.close", "subagents.stop"] if not discovery_fails else []
    ) + ["mcp.close", "provider.close", "bridge.close", "storage.close"]


def test_repeated_cancel_drains_before_dependencies_close(monkeypatch):
    async def run():
        gate = asyncio.Event()
        gateway, events = install_resources(monkeypatch, gate=gate)

        async def lifecycle():
            async with gateway.lifespan(FastAPI()):
                pass

        task = asyncio.create_task(lifecycle())
        while "manager.waiting" not in events:
            await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert "provider.close" not in events
        gate.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert events[-5:] == [
            "manager.close",
            "subagents.stop",
            "provider.close",
            "bridge.close",
            "storage.close",
        ]

    asyncio.run(run())


def test_real_subagent_thread_closed_when_agent_build_fails(tmp_path, monkeypatch):
    gateway = import_module("app.gateway.app")
    config = load_config()
    from mini_deerflow.persistence.config import DatabaseConfig

    config.database = DatabaseConfig(backend="memory")
    config.sandbox.base_dir = str(tmp_path / "home")
    monkeypatch.setattr(gateway, "load_config", lambda: config)
    monkeypatch.setattr(gateway, "create_chat_model", lambda **kwargs: object())

    def fail(**kwargs):
        raise ValueError("assembly failed after thread start")

    monkeypatch.setattr(gateway, "make_lead_agent", fail)
    app = FastAPI()

    async def run():
        with pytest.raises(ValueError):
            async with gateway.lifespan(app):
                raise AssertionError("startup must fail")
        assert not app.state.subagent_runtime._thread.is_alive()
        assert app.state.subagent_runtime.active_count == 0

    asyncio.run(run())


def test_shutdown_drains_real_manager_and_active_child(tmp_path, monkeypatch):
    from threading import Event
    from mini_deerflow.runtime import agent_runtime
    from mini_deerflow.persistence.config import DatabaseConfig
    from mini_deerflow.runtime.run_schemas import RunStatus
    from mini_deerflow.subagents.executor import SubagentStatus

    gateway = import_module("app.gateway.app")
    config = load_config()
    config.database = DatabaseConfig(backend="memory")
    config.sandbox.base_dir = str(tmp_path / "home")
    monkeypatch.setattr(gateway, "load_config", lambda: config)
    monkeypatch.setattr(agent_runtime, "load_config", lambda: config)
    monkeypatch.setattr(gateway, "create_chat_model", lambda **kwargs: object())
    parent_started, parent_cleaned = Event(), Event()
    child_started, child_cleaned = Event(), Event()

    class Agent:
        async def astream(self, *args, **kwargs):
            parent_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                parent_cleaned.set()
            if False:
                yield None

    class Executor:
        async def run(self, *args):
            child_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0.01)
                child_cleaned.set()

    monkeypatch.setattr(gateway, "make_lead_agent", lambda **kwargs: Agent())
    executor = Executor()
    executor.config = config
    app = FastAPI()

    async def run():
        async with gateway.lifespan(app):
            snapshot = await app.state.run_manager.create_run(
                thread_id="shutdown", user_id="u", message="工作"
            )
            execution = app.state.subagent_runtime.submit(
                executor, "工作", {}, [], "child"
            )
            assert await asyncio.to_thread(parent_started.wait, 2)
            assert await asyncio.to_thread(child_started.wait, 2)
            # 退出时主 Run 和子执行都尚未结束，必须由 lifespan 主动清理。
            assert not parent_cleaned.is_set() and not child_cleaned.is_set()
        assert parent_cleaned.is_set() and child_cleaned.is_set()
        assert execution.result.status == SubagentStatus.CANCELLED
        final = await app.state.run_manager.get_run(snapshot.run_id)
        assert final.status == RunStatus.CANCELLED
        assert not app.state.subagent_runtime._thread.is_alive()

    asyncio.run(run())
