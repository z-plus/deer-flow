"""真实本地文件与 create_agent 工具注入验收，不调用模型服务。"""

import json
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain.agents import create_agent
from mini_deerflow.agents.thread_state import ThreadState
from mini_deerflow.sandbox.workspace import ThreadDataMiddleware
from mini_deerflow.sandbox.middleware import SandboxMiddleware, release_runtime_sandbox
from mini_deerflow.sandbox.config import SandboxConfig
from mini_deerflow.sandbox.sandbox_provider import (
    get_sandbox_provider,
    shutdown_sandbox_provider,
)
from mini_deerflow.tools.filesystem import (
    create_filesystem_tools,
    write_file,
    read_file,
    str_replace,
    glob,
)


@pytest.fixture(autouse=True)
def provider(tmp_path):
    service = get_sandbox_provider(SandboxConfig(base_dir=tmp_path))
    yield service
    shutdown_sandbox_provider()


@pytest.fixture
def file_runtime(tmp_path):
    context = {"user_id": "u", "thread_id": "t"}
    state = ThreadDataMiddleware(tmp_path).before_agent(
        {}, SimpleNamespace(context=context)
    )
    runtime = SimpleNamespace(state=state, context=context)
    state.update(SandboxMiddleware().before_agent(state, runtime))
    yield runtime
    release_runtime_sandbox(context)


def test_create_read_edit_search_and_read_before_write(tmp_path, file_runtime):
    r = file_runtime
    path = "/mnt/user-data/workspace/笔记.md"
    assert write_file(r, path, "hello") == "OK"
    with pytest.raises(PermissionError):
        str_replace(r, path, "hello", "world")
    assert read_file(r, path) == "hello"
    assert str_replace(r, path, "hello", "world") == "OK"
    assert read_file(r, path) == "world"
    found = json.loads(glob(r, "**/*.md"))
    assert found["paths"] == [path]
    with pytest.raises(PermissionError):
        write_file(r, "/mnt/user-data/workspace/../../escape", "bad")
    with pytest.raises(PermissionError):
        read_file(r, str(tmp_path / "outside"))


def test_tools_hide_runtime_and_work_in_real_graph(tmp_path):
    tools = create_filesystem_tools()
    for tool in tools:
        assert "runtime" not in tool.tool_call_schema.model_json_schema()["properties"]

    class Model(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

    model = Model(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "write_file",
                        "args": {
                            "path": "/mnt/user-data/workspace/test.txt",
                            "content": "created",
                        },
                        "id": "call-1",
                        "type": "tool_call",
                    }
                ],
            ),
            AIMessage(content="done"),
        ]
    )
    graph = create_agent(
        model=model,
        tools=tools,
        context_schema=dict,
        state_schema=ThreadState,
        middleware=[ThreadDataMiddleware(tmp_path), SandboxMiddleware()],
    )
    result = graph.invoke(
        {"messages": [HumanMessage(content="create file")]},
        context={"user_id": "u", "thread_id": "t"},
    )
    from pathlib import Path

    assert (Path(result["thread_data"]["workspace_path"]) / "test.txt").read_text(
        encoding="utf-8"
    ) == "created"
    assert result["messages"][-1].content == "done"


def test_real_command_output_failure_and_timeout(tmp_path):
    import os
    import threading
    from mini_deerflow.sandbox.commands import execute
    from mini_deerflow.tools.filesystem import _command_result

    result = execute("echo hello", tmp_path, threading.Event())
    assert result["exit_code"] == 0 and "hello" in result["stdout"]
    result = execute("exit 7", tmp_path, threading.Event())
    assert result["exit_code"] == 7
    with pytest.raises(RuntimeError):
        _command_result(result)
    result = execute(
        "Start-Sleep -Seconds 5" if os.name == "nt" else "sleep 5",
        tmp_path,
        threading.Event(),
        timeout=0.2,
    )
    assert result["stop_reason"] == "timed_out"


def test_async_graph_injects_runtime_and_executes_files(tmp_path):
    import asyncio

    class Model(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

    async def run():
        model = Model(
            responses=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "write_file",
                            "args": {
                                "path": "/mnt/user-data/workspace/async.txt",
                                "content": "async created",
                            },
                            "id": "async-1",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessage(content="done"),
            ]
        )
        graph = create_agent(
            model=model,
            tools=create_filesystem_tools(),
            context_schema=dict,
            state_schema=ThreadState,
            middleware=[ThreadDataMiddleware(tmp_path), SandboxMiddleware()],
        )
        result = await graph.ainvoke(
            {"messages": [HumanMessage(content="create")]},
            context={"user_id": "u", "thread_id": "async"},
        )
        from pathlib import Path

        assert (Path(result["thread_data"]["workspace_path"]) / "async.txt").read_text(
            encoding="utf-8"
        ) == "async created"

    asyncio.run(run())


def test_async_command_cancel_cleans_worker(tmp_path):
    import asyncio
    import os
    from mini_deerflow.sandbox.commands import execute_async

    async def run():
        task = asyncio.create_task(
            execute_async(
                "Start-Sleep -Seconds 10" if os.name == "nt" else "sleep 10", tmp_path
            )
        )
        await asyncio.sleep(0.3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)

    asyncio.run(run())
