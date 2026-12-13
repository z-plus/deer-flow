"""真实本地 MCP stdio 服务，不使用在线模型；覆盖协议与资源所有权。"""

import asyncio
import json
from pathlib import Path
import sys
from types import SimpleNamespace

from mini_deerflow.agents import make_lead_agent
from langchain_core.messages import AIMessage, ToolMessage
import pytest

from mini_deerflow.config import MCPConfig
from mini_deerflow.mcp.config import MCPServerConfig
from mini_deerflow.mcp.runtime import MCPRuntime
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel


class ToolAwareFakeModel(FakeMessagesListChatModel):
    """本地脚本化模型，仅用于验证真实 MCP 调用，不读取模型凭据。"""

    def bind_tools(self, tools, **kwargs):
        return self


@pytest.fixture(autouse=True)
def template_config(monkeypatch):
    import mini_deerflow.config as config

    monkeypatch.setattr(
        config,
        "DEFAULT_CONFIG_PATH",
        Path(__file__).resolve().parents[1] / "config.example.yaml",
    )


def settings():
    from mini_deerflow.mcp import demo_server

    return MCPConfig(
        servers={
            "math": MCPServerConfig(
                command=sys.executable, args=[str(Path(demo_server.__file__).resolve())]
            )
        }
    )


@pytest.mark.parametrize(
    "selector", [False, True] if sys.platform == "win32" else [False]
)
def test_real_stdio_graph_reuse_isolation_and_sync_bridge(tmp_path, selector):
    async def run():
        service = MCPRuntime(settings(), tmp_path)
        try:
            tools = await service.discover([])
            assert {t.name for t in tools} == {
                "mcp_math_multiply",
                "mcp_math_session_info",
            }
            model = ToolAwareFakeModel(
                responses=[
                    AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "mcp_math_multiply",
                                "args": {"a": 6, "b": 7},
                                "id": "call-mcp",
                            }
                        ],
                    ),
                    AIMessage(content="42"),
                ]
            )
            # 使用真实 ToolNode 检验隐藏 runtime 注入与 ToolMessage 配对。
            agent = make_lead_agent(model=model, tools=tools)
            result = await agent.ainvoke(
                {"messages": [{"role": "user", "content": "6乘7"}]},
                context={"user_id": "u", "thread_id": "t"},
            )
            message = next(m for m in result["messages"] if isinstance(m, ToolMessage))
            assert message.tool_call_id == "call-mcp"
            assert "42" in str(message.content)
            info = next(t for t in tools if t.name.endswith("session_info"))
            runtime = SimpleNamespace(context={"user_id": "u", "thread_id": "t"})
            first = await info.coroutine(runtime=runtime)
            # 同步入口在线程池运行，把执行桥接回 Gateway 循环。
            second = await asyncio.to_thread(info.func, runtime=runtime)
            a = json.loads(first[0][0]["text"])
            b = json.loads(second[0][0]["text"])
            assert a["pid"] == b["pid"]
            assert (a["calls"], b["calls"]) == (1, 2)
            other = await info.coroutine(
                runtime=SimpleNamespace(context={"user_id": "other", "thread_id": "t"})
            )
            assert json.loads(other[0][0]["text"])["calls"] == 1
            assert len(service._sessions) == 2
            owners = [entry.owner for entry in service._sessions.values()]
        finally:
            await service.aclose()
        assert not service._sessions
        assert all(owner.done() for owner in owners)
        if selector:
            assert service._thread is not None and not service._thread.is_alive()

    asyncio.run(run(), loop_factory=asyncio.SelectorEventLoop if selector else None)


def test_invalid_config_and_identity(tmp_path):
    from pydantic import ValidationError

    for config in [
        {"command": ""},
        {"transport": "http", "url": "file:///secret"},
        {"transport": "sse", "url": "https://user:pass@example.com"},
    ]:
        with pytest.raises(ValidationError):
            MCPServerConfig(**config)
    with pytest.raises(ValueError):
        MCPRuntime._identity(SimpleNamespace(context={"thread_id": "t"}))


def test_initialization_timeout_closes_in_own_task(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    from langchain_mcp_adapters.client import MultiServerMCPClient

    async def run():
        cleaned = asyncio.Event()

        @asynccontextmanager
        async def session(self, server):
            owner = asyncio.current_task()
            try:
                await asyncio.Event().wait()
                yield object()
            finally:
                assert asyncio.current_task() is owner
                cleaned.set()

        monkeypatch.setattr(MultiServerMCPClient, "session", session)
        service = MCPRuntime(
            MCPConfig(
                servers={
                    "fake": MCPServerConfig(
                        transport="http", url="http://localhost/mcp"
                    )
                },
                init_timeout_seconds=0.05,
            ),
            tmp_path,
        )
        # 聚焦首次会话初始化卡住，不需要先重复测试工具发现。
        service._definitions["fake"] = {}
        with pytest.raises(TimeoutError):
            await service._call("fake", "wait", {"user_id": "u", "thread_id": "t"}, {})
        assert cleaned.is_set()
        assert not service._sessions
        await service.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("ending", ["cancel", "timeout", "close", "child_cancel"])
def test_cancellation_drains_owner_and_releases_cache(tmp_path, monkeypatch, ending):
    from contextlib import asynccontextmanager
    from langchain_mcp_adapters.client import MultiServerMCPClient
    import langchain_mcp_adapters.tools as adapter

    async def run():
        entered, cleaned, started = asyncio.Event(), asyncio.Event(), asyncio.Event()
        owners = []

        @asynccontextmanager
        async def session(self, server):
            owner = asyncio.current_task()
            owners.append(owner)
            try:
                yield object()
            finally:
                assert asyncio.current_task() is owner
                cleaned.set()

        async def remote_call(**kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                entered.set()

        from langchain_core.tools import StructuredTool

        remote = StructuredTool(
            name="wait",
            description="wait",
            args_schema={"type": "object", "properties": {}},
            coroutine=remote_call,
        )

        async def load(session):
            return [remote]

        monkeypatch.setattr(MultiServerMCPClient, "session", session)
        monkeypatch.setattr(adapter, "load_mcp_tools", load)
        service = MCPRuntime(
            MCPConfig(
                call_timeout_seconds=0.1 if ending == "timeout" else 60.0,
                servers={
                    "fake": MCPServerConfig(
                        transport="http", url="http://localhost/mcp"
                    )
                },
            ),
            tmp_path,
        )
        tools = await service.discover([])
        owners.clear()  # 发现由当前调用 Task 管理；下文只断言缓存会话 owner 已退出。
        cleaned.clear()
        runtime = SimpleNamespace(context={"user_id": "u", "thread_id": "t"})
        if ending == "child_cancel":
            from threading import Event

            child_cancel = Event()

            def child():
                async def call():
                    task = asyncio.create_task(tools[0].coroutine(runtime=runtime))
                    await asyncio.to_thread(child_cancel.wait)
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task

                asyncio.run(call())

            task = asyncio.create_task(asyncio.to_thread(child))
        else:
            task = asyncio.create_task(tools[0].coroutine(runtime=runtime))
        await started.wait()
        if ending == "cancel":
            task.cancel()
        elif ending == "close":
            await service.aclose()
        elif ending == "child_cancel":
            child_cancel.set()
        if ending == "child_cancel":
            await task
        else:
            with pytest.raises(
                TimeoutError if ending == "timeout" else asyncio.CancelledError
            ):
                await task
        assert entered.is_set() and cleaned.is_set()
        assert not service._sessions
        await service.aclose()
        assert all(owner.done() for owner in owners)

    asyncio.run(run())
