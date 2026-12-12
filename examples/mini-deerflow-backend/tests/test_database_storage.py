"""实际 SQLite 重开、Run 与 checkpoint 一起恢复；不调用真实模型服务。"""

import asyncio
import os
from datetime import UTC, datetime

import pytest
from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage
from pydantic import ValidationError

from mini_deerflow.persistence.config import DatabaseConfig
from mini_deerflow.persistence.provider import open_storage, postgres_urls, drain_close
from mini_deerflow.runtime import RunManager, RunSnapshot, RunStatus
from mini_deerflow.streaming import MemoryStreamBridge
from mini_deerflow.streaming.base import StreamGap


class Model(FakeMessagesListChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


def test_default_database_directory_follows_workspace(tmp_path):
    from mini_deerflow.config import load_config

    source = tmp_path / "config.yaml"
    source.write_text(
        "sandbox:\n  base_dir: workspace\ndatabase:\n  backend: sqlite\n  sqlite_dir: null\n",
        encoding="utf-8",
    )
    config = load_config(source)
    assert (
        config.database.sqlite_path
        == tmp_path / "workspace" / "database" / "deerflow.db"
    )


def test_sqlite_run_and_checkpoint_survive_reopening(tmp_path):
    config = DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path))
    options = {"configurable": {"thread_id": "persist-thread"}}

    async def run():
        async with open_storage(config) as first:
            now = datetime.now(UTC)
            source = RunSnapshot(
                "persist-run", "persist-thread", "u", RunStatus.QUEUED, now, now
            )
            await first.run_store.put(source)
            await first.run_store.put(source)  # 基础 put 覆盖行为与内存实现一致。
            assert (
                await first.run_store.update_status("missing", RunStatus.FAILED)
                is False
            )
            await first.run_store.update_status(source.run_id, RunStatus.COMPLETED)
            assert await first.run_store.get(source.run_id, user_id="other") is None
            graph = create_agent(
                Model(responses=[AIMessage(content="first")]),
                tools=[],
                checkpointer=first.checkpointer,
            )
            await graph.ainvoke(
                {"messages": [HumanMessage(content="remember red")]}, config=options
            )
        # 完整退出连接上下文后再构造，证明不是复用内存对象造成的假恢复。
        async with open_storage(config) as second:
            stored = await second.run_store.get("persist-run", user_id="u")
            assert stored.status == RunStatus.COMPLETED
            assert stored.created_at.tzinfo is not None
            graph = create_agent(
                Model(responses=[AIMessage(content="second")]),
                tools=[],
                checkpointer=second.checkpointer,
            )
            result = await graph.ainvoke(
                {"messages": [HumanMessage(content="what color?")]}, config=options
            )
            assert [
                m.content for m in result["messages"] if isinstance(m, HumanMessage)
            ] == ["remember red", "what color?"]
            bridge = MemoryStreamBridge()
            manager = RunManager(graph, bridge, store=second.run_store)
            assert (await manager.get_run("persist-run")).status == RunStatus.COMPLETED
            events = [event async for event in manager.stream("persist-run")]
            assert len(events) == 1 and isinstance(events[0], StreamGap)
            await manager.aclose()
            await bridge.close()

    asyncio.run(run())


def test_sqlite_manager_completion_reopens_as_record(tmp_path):
    class Agent:
        async def astream(self, *args, **kwargs):
            yield "values", {"messages": []}

    async def run():
        config = DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path))
        async with open_storage(config) as storage:
            bridge = MemoryStreamBridge()
            manager = RunManager(Agent(), bridge, store=storage.run_store)
            created = await manager.create_run(
                thread_id="t", user_id="u", message="question"
            )
            await asyncio.gather(*list(manager._tasks.values()))
            await manager.aclose()
            await bridge.close()
        async with open_storage(config) as storage:
            assert (
                await storage.run_store.get(created.run_id)
            ).status == RunStatus.COMPLETED

    asyncio.run(run())


def test_gateway_uses_unified_sqlite_after_restart(monkeypatch):
    from importlib import import_module
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from fastapi import FastAPI
    from mini_deerflow.config import AppConfig

    gateway = import_module("app.gateway.app")
    runtime_module = import_module(gateway.ReloadingAgentRuntime.__module__)
    model = Model(responses=[AIMessage(content="first"), AIMessage(content="second")])
    with TemporaryDirectory(
        prefix=".dbgw-", dir=Path(__file__).resolve().parents[3]
    ) as root:
        config = AppConfig(
            database={"backend": "sqlite", "sqlite_dir": root + "/sql"},
            sandbox={"base_dir": root + "/workspace"},
        )
        monkeypatch.setattr(
            gateway, "load_config", lambda: config.model_copy(deep=True)
        )
        monkeypatch.setattr(
            runtime_module, "load_config", lambda: config.model_copy(deep=True)
        )
        monkeypatch.setattr(gateway, "create_chat_model", lambda **kwargs: model)

        async def run():
            first = FastAPI()
            async with gateway.lifespan(first):
                created = await first.state.run_manager.create_run(
                    thread_id="restart", user_id="u", message="remember red"
                )
                await asyncio.gather(*list(first.state.run_manager._tasks.values()))
                assert (
                    await first.state.run_manager.get_run(created.run_id)
                ).status == RunStatus.COMPLETED
            second = FastAPI()
            async with gateway.lifespan(second):
                assert (
                    await second.state.run_manager.get_run(created.run_id)
                ).status == RunStatus.COMPLETED
                result = await second.state.agent.ainvoke(
                    {"messages": [HumanMessage(content="what color?")]},
                    config={"configurable": {"thread_id": "restart"}},
                    context={"user_id": "u", "thread_id": "restart"},
                )
                assert [
                    m.content for m in result["messages"] if isinstance(m, HumanMessage)
                ] == ["remember red", "what color?"]

        asyncio.run(run())


def test_memory_does_not_persist_between_storage_contexts():
    async def run():
        async with open_storage(DatabaseConfig()) as first:
            now = datetime.now(UTC)
            await first.run_store.put(
                RunSnapshot("r", "t", "u", RunStatus.QUEUED, now, now)
            )
        async with open_storage(DatabaseConfig()) as second:
            assert await second.run_store.get("r") is None

    asyncio.run(run())


def test_database_configuration_and_credential_reference(monkeypatch):
    with pytest.raises(ValidationError):
        DatabaseConfig(backend="postgres")
    with pytest.raises(ValidationError):
        DatabaseConfig(backend="unknown")
    monkeypatch.setenv(
        "TEST_DB_CONNECTION", "postgresql://user:fake-password@localhost/test_database"
    )
    orm, checkpoint = postgres_urls("$TEST_DB_CONNECTION")
    assert orm.drivername == "postgresql+asyncpg"
    assert checkpoint.startswith("postgresql://")
    with pytest.raises(ValueError, match="有效"):
        postgres_urls("sqlite://secret-value")
    with pytest.raises(ValueError):
        postgres_urls("$MISSING_DB_VARIABLE")


def test_postgres_sql_compiles_without_server():
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.dialects.postgresql import insert
    from mini_deerflow.runtime.run_store.run_sql import RunRow

    statement = (
        insert(RunRow)
        .values(run_id="r")
        .on_conflict_do_update(
            index_elements=[RunRow.run_id], set_={"status": "completed"}
        )
    )
    assert "ON CONFLICT" in str(statement.compile(dialect=postgresql.dialect()))


def test_database_changes_require_restart(monkeypatch, caplog):
    from importlib import import_module
    from mini_deerflow.config import AppConfig

    gateway = import_module("app.gateway.app")
    module = import_module(gateway.ReloadingAgentRuntime.__module__)
    startup = AppConfig()
    changed = startup.model_copy(deep=True)
    changed.database.backend = "sqlite"
    agent = object()
    runtime = module.ReloadingAgentRuntime(
        config=startup, model=object(), tools=[], checkpointer=object(), agent=agent
    )
    monkeypatch.setattr(module, "load_config", lambda: changed)
    assert runtime._select_agent() is agent
    assert runtime._config.database.backend == "memory"
    assert "database" in caplog.text


def test_close_is_drained_before_cancellation_propagates():
    async def run():
        started, proceed, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def close():
            started.set()
            await proceed.wait()
            closed.set()

        task = asyncio.create_task(drain_close(close()))
        await started.wait()
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        proceed.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert closed.is_set()

    asyncio.run(run())


@pytest.mark.skipif(
    not os.getenv("MINI_DEERFLOW_TEST_POSTGRES_URL"), reason="未提供专用测试 PostgreSQL"
)
def test_postgres_live_run_and_checkpoint():
    # 只允许显式专用测试库，不自动读取操作者的生产 DATABASE_URL。
    from uuid import uuid4

    identity = "test-" + uuid4().hex
    config = DatabaseConfig(
        backend="postgres", postgres_url=os.environ["MINI_DEERFLOW_TEST_POSTGRES_URL"]
    )

    async def run():
        async with open_storage(config) as storage:
            now = datetime.now(UTC)
            await storage.run_store.put(
                RunSnapshot(identity, identity, "test", RunStatus.QUEUED, now, now)
            )
            await storage.run_store.update_status(identity, RunStatus.COMPLETED)
            graph = create_agent(
                Model(responses=[AIMessage(content="ok")]),
                tools=[],
                checkpointer=storage.checkpointer,
            )
            await graph.ainvoke(
                {"messages": [HumanMessage(content="hello")]},
                config={"configurable": {"thread_id": identity}},
            )
        async with open_storage(config) as storage:
            assert (await storage.run_store.get(identity)).status == RunStatus.COMPLETED
            saved = await storage.checkpointer.aget_tuple(
                {"configurable": {"thread_id": identity}}
            )
            assert saved is not None

    # psycopg 异步连接要求 Windows 使用 Selector，而非 Proactor 事件循环。
    if os.name == "nt":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(run())
