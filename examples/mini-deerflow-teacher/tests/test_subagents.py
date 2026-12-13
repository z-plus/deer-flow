"""用离线模型验证真实委派图、跨循环身份、超时取消与资源排空。"""

import asyncio
from concurrent.futures import Future
import json
from pathlib import Path
from threading import Event, get_ident
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from mini_deerflow.agents import make_lead_agent
from mini_deerflow.config import load_config
from mini_deerflow.sandbox.sandbox_provider import shutdown_sandbox_provider
from mini_deerflow.skills.catalog import SkillCatalog
from mini_deerflow.subagents.config import get_subagent_config
from mini_deerflow.subagents.executor import SubagentExecutor, SubagentStatus
from mini_deerflow.subagents.runtime import SubagentRuntime
from mini_deerflow.subagents.task_tool import create_task_tool
from mini_deerflow.tools import add
from mini_deerflow.tools.filesystem import create_filesystem_tools
from test_create_agent import ToolAwareFakeModel


def configuration(tmp_path):
    config = load_config()
    config.sandbox.base_dir = str(tmp_path / "home")
    config.subagents.timeout_seconds = 2.0
    return config


def call(name, args, ident):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": ident}])


@pytest.mark.parametrize("synchronous", [False, True])
def test_real_parent_child_tool_loop(tmp_path, synchronous):
    config = configuration(tmp_path)
    catalog = SkillCatalog(config.skills.root, config.skills.enabled)
    child_thread_ids = []

    def child_model():
        child_thread_ids.append(get_ident())
        return ToolAwareFakeModel(
            responses=[
                call("add", {"a": 2, "b": 3}, "child-add"),
                AIMessage(
                    content="子任务答案是5",
                    usage_metadata={
                        "input_tokens": 4,
                        "output_tokens": 2,
                        "total_tokens": 6,
                    },
                ),
            ]
        )

    async def run():
        service = SubagentRuntime()
        await service.start()
        try:
            task = create_task_tool(
                service=service,
                config=config,
                tools=[add],
                catalog=catalog,
                model_factory=child_model,
            )
            parent = ToolAwareFakeModel(
                responses=[
                    call("task", {"prompt": "计算2+3"}, "parent-task"),
                    AIMessage(content="汇总：5"),
                ]
            )
            agent = make_lead_agent(
                parent, [task], config=config, skills_catalog=catalog
            )
            args = {"messages": [HumanMessage(content="完成独立计算")]}
            context = {"user_id": "u", "thread_id": "t"}
            if synchronous:
                # 同步 invoke 在工作线程阻塞，子任务仍在专属循环。
                state = await asyncio.to_thread(agent.invoke, args, context=context)
            else:
                state = await agent.ainvoke(args, context=context)
            message = next(m for m in state["messages"] if isinstance(m, ToolMessage))
            payload = json.loads(message.content)
            assert message.tool_call_id == "parent-task"
            assert payload["task_id"] != payload["external_task_id"] == "parent-task"
            assert payload["status"] == "completed"
            assert payload["result"] == "子任务答案是5"
            assert payload["token_usage"]["total_tokens"] == 6
            assert state["messages"][-1].content == "汇总：5"
            assert not any(
                isinstance(m, ToolMessage) and m.tool_call_id == "child-add"
                for m in state["messages"]
            )
            assert service.active_count == 0
            assert child_thread_ids[0] != get_ident()
        finally:
            await service.stop()
            shutdown_sandbox_provider()
        assert not service._thread.is_alive()

    asyncio.run(run())


def test_child_file_tools_and_turn_cap(tmp_path):
    config = configuration(tmp_path)
    config.subagents.max_turns = 2
    catalog = SkillCatalog(config.skills.root, config.skills.enabled)
    child = ToolAwareFakeModel(
        responses=[
            call(
                "write_file",
                {"path": "/mnt/user-data/outputs/result.txt", "content": "hello"},
                "write",
            ),
            AIMessage(
                content="已有部分结果",
                tool_calls=[
                    {"name": "task", "args": {"prompt": "禁止递归"}, "id": "recursive"}
                ],
            ),
        ]
    )
    executor = SubagentExecutor(
        config=config,
        role=get_subagent_config("general-purpose"),
        tools=create_filesystem_tools(),
        catalog=catalog,
        model_factory=lambda: child,
    )

    async def run():
        service = SubagentRuntime()
        await service.start()
        try:
            execution = service.submit(
                executor,
                "创建产物",
                {"user_id": "u", "thread_id": "t"},
                [],
                "file-task",
            )
            result = await service.wait(execution)
            assert result.status == SubagentStatus.COMPLETED
            assert result.stop_reason == "turn_capped"
            assert "task" not in child.bound_tool_names
            assert (
                next(Path(config.sandbox.base_dir).rglob("result.txt")).read_text()
                == "hello"
            )
        finally:
            await service.stop()
            shutdown_sandbox_provider()

    asyncio.run(run())


@pytest.mark.parametrize("ending", ["timeout", "parent_cancel", "stop", "failed"])
def test_timeout_cancel_stop_and_failure(ending):
    started, cleaned = Event(), Event()
    config = load_config()
    config.subagents.timeout_seconds = 0.03 if ending == "timeout" else 10.0

    class Executor:
        async def run(self, prompt, context, skills, result):
            started.set()
            try:
                if ending == "failed":
                    raise ValueError("故意失败")
                await asyncio.Event().wait()
            finally:
                # 人工延迟清理，证明父等待/stop 返回时已排空，而非只发取消。
                await asyncio.sleep(0.03)
                cleaned.set()

    executor = Executor()
    executor.config = config

    async def run():
        service = SubagentRuntime()
        await service.start()
        execution = service.submit(executor, "工作", {}, [], "same-provider-id")
        try:
            await asyncio.to_thread(started.wait, 2)
            if ending == "parent_cancel":
                waiter = asyncio.create_task(service.wait(execution))
                await asyncio.sleep(0)
                waiter.cancel()
                await asyncio.sleep(0.01)
                waiter.cancel()  # 重复取消仍须排空
                with pytest.raises(asyncio.CancelledError):
                    await waiter
                result = execution.done.result()
            elif ending == "stop":
                await service.stop()
                result = execution.done.result()
            else:
                result = await service.wait(execution)
            expected = {
                "timeout": SubagentStatus.TIMED_OUT,
                "parent_cancel": SubagentStatus.CANCELLED,
                "stop": SubagentStatus.CANCELLED,
                "failed": SubagentStatus.FAILED,
            }[ending]
            assert result.status == expected
            assert cleaned.is_set()
            assert service.active_count == 0
        finally:
            await service.stop()
        assert not service._thread.is_alive()

    asyncio.run(run())


def test_unknown_role_and_total_limit():
    config = load_config()
    config.subagents.max_total_per_run = 1
    catalog = SkillCatalog(config.skills.root, config.skills.enabled)
    from mini_deerflow.subagents.executor import SubagentResult

    def submitted(*args):
        done = Future()
        result = SubagentResult(external_task_id="id")
        result.finish(SubagentStatus.COMPLETED)
        done.set_result(result)
        return SimpleNamespace(done=done, result=result)

    service = SimpleNamespace(submit=submitted)
    task = create_task_tool(
        service=service,
        config=config,
        tools=[add],
        catalog=catalog,
        model_factory=lambda: None,
    )
    runtime = SimpleNamespace(
        context={"user_id": "u", "thread_id": "t"}, state={}, tool_call_id="id"
    )
    with pytest.raises(ValueError):
        task.func(runtime=runtime, prompt="工作", subagent_type="unknown")
    assert task.func(runtime=runtime, prompt="工作").status == "success"
    with pytest.raises(PermissionError):
        task.func(runtime=runtime, prompt="第二次")


def test_capacity_pending_cancel_and_unique_execution_ids():
    config = load_config()
    config.subagents.timeout_seconds = 2.0
    started = Event()
    ran = []

    class Executor:
        async def run(self, prompt, context, skills, result):
            ran.append(prompt)
            started.set()
            await asyncio.Event().wait()

    executor = Executor()
    executor.config = config

    async def run():
        service = SubagentRuntime(max_concurrent=1)
        await service.start()
        try:
            first = service.submit(executor, "first", {}, [], "same-id")
            assert await asyncio.to_thread(started.wait, 1)
            second = service.submit(executor, "second", {}, [], "same-id")
            assert first.result.task_id != second.result.task_id
            service.cancel(second)
            result = await service.wait(second)
            assert result.status == SubagentStatus.CANCELLED
            assert ran == ["first"]
        finally:
            await service.stop()
        assert first.result.status == SubagentStatus.CANCELLED
        assert service.active_count == 0

    asyncio.run(run())


def test_gateway_stream_delegates_and_closes_runtime(tmp_path, monkeypatch):
    from importlib import import_module
    from fastapi.testclient import TestClient
    from mini_deerflow.persistence.config import DatabaseConfig

    gateway = import_module("app.gateway.app")
    config = configuration(tmp_path)
    config.database = DatabaseConfig(backend="memory")
    monkeypatch.setattr(gateway, "load_config", lambda: config)
    from app.gateway import agent_runtime

    monkeypatch.setattr(agent_runtime, "load_config", lambda: config)
    models = [
        ToolAwareFakeModel(
            responses=[
                call("task", {"prompt": "独立分析"}, "http-task"),
                AIMessage(content="汇总结果"),
            ]
        ),
        ToolAwareFakeModel(responses=[AIMessage(content="子分析完成")]),
    ]
    monkeypatch.setattr(gateway, "create_chat_model", lambda **kwargs: models.pop(0))
    app = gateway.create_app()
    with TestClient(app) as client:
        assert (
            client.post(
                "/api/auth/register",
                json={"email": "subagent@example.com", "password": "subagent-password"},
            ).status_code
            == 201
        )
        client.headers["X-CSRF-Token"] = client.cookies["csrf_token"]
        response = client.post(
            "/api/threads/http-thread/stream",
            json={"message": "分析任务"},
        )
        assert response.status_code == 200
        assert "汇总结果" in response.text
        checkpoint = app.state.checkpointer.get_tuple(
            {"configurable": {"thread_id": "http-thread"}}
        )
        messages = checkpoint.checkpoint["channel_values"]["messages"]
        result = next(
            m
            for m in messages
            if isinstance(m, ToolMessage) and m.tool_call_id == "http-task"
        )
        assert result.additional_kwargs["subagent_result"]["result"] == "子分析完成"
        assert app.state.subagent_runtime.active_count == 0
    assert not app.state.subagent_runtime._thread.is_alive()
