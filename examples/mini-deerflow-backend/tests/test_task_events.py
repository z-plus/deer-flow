"""父工具事件、并发隔离、取消终态及 SQLite 重放的离线执行检查。"""

import asyncio
from threading import Event
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool

from mini_deerflow.agents import make_lead_agent
from mini_deerflow.config import load_config
from mini_deerflow.persistence.config import DatabaseConfig
from mini_deerflow.persistence.provider import open_storage
from mini_deerflow.runtime import RunManager
from mini_deerflow.sandbox.sandbox_provider import shutdown_sandbox_provider
from mini_deerflow.skills.catalog import SkillCatalog
from mini_deerflow.streaming import MemoryStreamBridge
from mini_deerflow.streaming.database import DatabaseStreamBridge
from mini_deerflow.subagents.runtime import SubagentRuntime
from mini_deerflow.subagents.step_events import StepCollector
from mini_deerflow.subagents.task_tool import create_task_tool
from mini_deerflow.subagents.events import PUBLISHER_KEY
from mini_deerflow.tools import add
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel


class ToolAwareFakeModel(FakeMessagesListChatModel):
    """支持工具绑定的本地假模型，不调用在线供应商。"""

    def bind_tools(self, tools, **kwargs):
        return self


def usage(n):
    return {"input_tokens": n, "output_tokens": 0, "total_tokens": n}


def call(name, ident, args):
    return {"name": name, "id": ident, "args": args}


def task_events(events):
    return [e.data for e in events if e.event == "custom"]


def setup(tmp_path):
    config = load_config()
    config.sandbox.base_dir = str(tmp_path / "h")
    config.subagents.event_poll_interval = 0.01
    return config, SkillCatalog(config.skills.root, config.skills.enabled)


def test_steps_multiple_tools_dedup_compaction_and_display_bounds():
    collector = StepCollector()
    ai = AIMessage(
        id="ai",
        content="abcdef",
        tool_calls=[call("write_file", "a", {"content": "long-content"})],
    )
    one = ToolMessage(id="one", tool_call_id="a", content="result-one")
    two = ToolMessage(id="two", tool_call_id="b", content="result-two")
    collector.capture([HumanMessage(content="任务"), ai, one, two], 4)
    collector.capture([HumanMessage(content="任务"), ai, one, two], 4)
    assert len(collector.steps) == 3
    assert collector.steps[0]["content"] == "abcd"
    assert collector.steps[0]["tool_calls"][0]["args_truncated"]
    collector.capture([one, two], 4)  # 摘要缩短历史，旧消息不重发
    collector.capture([one, two, AIMessage(id="new", content="新结果")], 4)
    assert len(collector.steps) == 4
    assert ai.content == "abcdef" and one.content == "result-one"


def test_parallel_tasks_and_reused_tool_id_across_runs(tmp_path):
    config, catalog = setup(tmp_path)
    parent = ToolAwareFakeModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    call("task", "a", {"prompt": "任务A"}),
                    call("task", "b", {"prompt": "任务B"}),
                ],
            ),
            AIMessage(content="汇总"),
            AIMessage(
                content="", tool_calls=[call("task", "a", {"prompt": "新Run复用ID"})]
            ),
            AIMessage(content="第二次汇总"),
        ]
    )

    def child():
        return ToolAwareFakeModel(
            responses=[
                AIMessage(
                    content="",
                    tool_calls=[call("add", "add", {"a": 1, "b": 2})],
                    usage_metadata=usage(10),
                ),
                AIMessage(content="答案3", usage_metadata=usage(20)),
            ]
        )

    async def run():
        service = SubagentRuntime()
        await service.start()
        bridge = MemoryStreamBridge()
        task = create_task_tool(
            service=service,
            config=config,
            tools=[add],
            catalog=catalog,
            model_factory=child,
        )
        manager = RunManager(
            make_lead_agent(parent, [task], config=config, skills_catalog=catalog),
            bridge,
        )
        try:
            snapshots = []
            groups = []
            for _ in range(2):
                snapshot = await manager.create_run(
                    thread_id="t", user_id="u", message="分析"
                )
                snapshots.append(snapshot)
                events = [e async for e in bridge.subscribe(snapshot.run_id)]
                groups.append(task_events(events))
            for snapshot, data in zip(snapshots, groups):
                assert all(e["run_id"] == snapshot.run_id for e in data)
                for execution in {e["execution_id"] for e in data}:
                    own = [e for e in data if e["execution_id"] == execution]
                    assert own[0]["type"] == "task_started"
                    assert own[-1]["type"] == "task_completed"
                    assert [e["sequence"] for e in own] == list(range(1, len(own) + 1))
                    steps = [e for e in own if e["type"] == "task_running"]
                    assert [e["message_index"] for e in steps] == [1, 2, 3]
                    assert [e["message"]["type"] for e in steps] == ["ai", "tool", "ai"]
                    assert own[-1]["usage"]["total_tokens"] == 30
            first_ids = {e["execution_id"] for e in groups[0]}
            assert first_ids.isdisjoint({e["execution_id"] for e in groups[1]})
        finally:
            await manager.aclose()
            await service.stop()
            await bridge.close()
            shutdown_sandbox_provider()

    asyncio.run(run())


@pytest.mark.parametrize("ending", ["failed", "timeout", "cancelled"])
def test_terminal_events_survive_parent_cancel_and_child_failures(tmp_path, ending):
    config, catalog = setup(tmp_path)
    config.subagents.timeout_seconds = 0.3 if ending == "timeout" else 3.0
    entered, cleaned = Event(), Event()

    @tool
    async def wait_tool() -> str:
        """等到取消并在退出时清理。"""
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()
        return "never"

    def child():
        if ending == "failed":
            response = AIMessage(
                content="失败兜底",
                additional_kwargs={"deerflow_error_fallback": True},
                usage_metadata=usage(10),
            )
        else:
            response = AIMessage(
                content="",
                tool_calls=[call("wait_tool", "wait", {})],
                usage_metadata=usage(10),
            )
        return ToolAwareFakeModel(responses=[response])

    async def run():
        service = SubagentRuntime()
        await service.start()
        bridge = MemoryStreamBridge()
        task = create_task_tool(
            service=service,
            config=config,
            tools=[wait_tool],
            catalog=catalog,
            model_factory=child,
        )
        parent = ToolAwareFakeModel(
            responses=[
                AIMessage(
                    content="", tool_calls=[call("task", "task", {"prompt": "工作"})]
                ),
                AIMessage(content="解释子任务情况"),
            ]
        )
        manager = RunManager(
            make_lead_agent(parent, [task], config=config, skills_catalog=catalog),
            bridge,
        )
        try:
            snapshot = await manager.create_run(
                thread_id="t", user_id="u", message="分析"
            )
            if ending == "cancelled":
                assert await asyncio.to_thread(entered.wait, 2)
                await manager.cancel_run(snapshot.run_id)
            events = [e async for e in bridge.subscribe(snapshot.run_id)]
            data = task_events(events)
            expected = {
                "failed": "task_failed",
                "timeout": "task_timed_out",
                "cancelled": "task_cancelled",
            }[ending]
            terminal = [
                e for e in data if e["type"] not in {"task_started", "task_running"}
            ]
            assert len(terminal) == 1 and terminal[0]["type"] == expected
            assert terminal[0]["usage"]["total_tokens"] == 10
            assert events.index(
                next(
                    e
                    for e in events
                    if e.event == "custom" and e.data["type"] == expected
                )
            ) < next(
                i
                for i, e in enumerate(events)
                if e.event == "status"
                and e.data["status"] in {"completed", "cancelled"}
            )
            if ending != "failed":
                assert cleaned.is_set()
            assert service.active_count == 0
        finally:
            await manager.aclose()
            await service.stop()
            await bridge.close()
            shutdown_sandbox_provider()

    asyncio.run(run())


def test_sqlite_task_history_and_cursor_replay(tmp_path):
    config, catalog = setup(tmp_path)
    config.database = DatabaseConfig(backend="sqlite", sqlite_dir=str(tmp_path / "db"))

    async def run():
        service = SubagentRuntime()
        await service.start()
        try:
            async with open_storage(config.database) as storage:
                task = create_task_tool(
                    service=service,
                    config=config,
                    tools=[],
                    catalog=catalog,
                    model_factory=lambda: ToolAwareFakeModel(
                        responses=[AIMessage(content="子结果")]
                    ),
                )
                parent = ToolAwareFakeModel(
                    responses=[
                        AIMessage(
                            content="",
                            tool_calls=[call("task", "task", {"prompt": "工作"})],
                        ),
                        AIMessage(content="最终汇总"),
                    ]
                )
                bridge = DatabaseStreamBridge(storage.conversations)
                manager = RunManager(
                    make_lead_agent(
                        parent,
                        [task],
                        config=config,
                        skills_catalog=catalog,
                        checkpointer=storage.checkpointer,
                    ),
                    bridge,
                    store=storage.run_store,
                )
                try:
                    snapshot = await manager.create_run(
                        thread_id="persist", user_id="u", message="工作"
                    )
                    events = [e async for e in bridge.subscribe(snapshot.run_id)]
                    custom = [e for e in events if e.event == "custom"]
                    assert custom[0].data["type"] == "task_started"
                    assert custom[-1].data["type"] == "task_completed"
                finally:
                    await manager.aclose()
                    await bridge.close()
            async with open_storage(config.database) as reopened:
                history = await reopened.conversations.history(snapshot.run_id)
                stored = [e for e in history if e["event"] == "custom"]
                assert [e["data"] for e in stored] == [e.data for e in custom]
                replay_bridge = DatabaseStreamBridge(reopened.conversations)
                replay = [
                    e
                    async for e in replay_bridge.subscribe(
                        snapshot.run_id, last_event_id=custom[0].id, finished=True
                    )
                ]
                replay_custom = [e for e in replay if e.event == "custom"]
                assert [e.id for e in replay_custom] == [e.id for e in custom[1:]]
                await replay_bridge.close()
        finally:
            await service.stop()
            shutdown_sandbox_provider()

    asyncio.run(run())


@pytest.mark.parametrize("synchronous", [False, True])
def test_standalone_graph_custom_writer(tmp_path, synchronous):
    config, catalog = setup(tmp_path)

    async def run():
        service = SubagentRuntime()
        await service.start()
        try:
            task = create_task_tool(
                service=service,
                config=config,
                tools=[],
                catalog=catalog,
                model_factory=lambda: ToolAwareFakeModel(
                    responses=[AIMessage(content="子结果")]
                ),
            )
            parent = ToolAwareFakeModel(
                responses=[
                    AIMessage(
                        content="",
                        tool_calls=[call("task", "standalone", {"prompt": "工作"})],
                    ),
                    AIMessage(content="汇总"),
                ]
            )
            agent = make_lead_agent(
                parent, [task], config=config, skills_catalog=catalog
            )
            context = {"user_id": "u", "thread_id": "standalone"}
            if synchronous:
                frames = await asyncio.to_thread(
                    lambda: list(
                        agent.stream(
                            {"messages": [HumanMessage(content="工作")]},
                            context=context,
                            stream_mode=["values", "custom"],
                        )
                    )
                )
            else:
                frames = [
                    frame
                    async for frame in agent.astream(
                        {"messages": [HumanMessage(content="工作")]},
                        context=context,
                        stream_mode=["values", "custom"],
                    )
                ]
            data = [data for mode, data in frames if mode == "custom"]
            assert [event["type"] for event in data] == [
                "task_started",
                "task_running",
                "task_completed",
            ]
        finally:
            await service.stop()
            shutdown_sandbox_provider()

    asyncio.run(run())


def test_failed_start_event_cancels_execution_without_leak(tmp_path):
    config, catalog = setup(tmp_path)

    class Publisher:
        async def publish(self, data):
            if data["type"] == "task_started":
                raise ValueError("event persistence unavailable")

    async def run():
        service = SubagentRuntime()
        await service.start()
        try:
            task = create_task_tool(
                service=service,
                config=config,
                tools=[],
                catalog=catalog,
                model_factory=lambda: ToolAwareFakeModel(
                    responses=[AIMessage(content="结果")]
                ),
            )
            runtime = SimpleNamespace(
                context={"user_id": "u", "thread_id": "t", PUBLISHER_KEY: Publisher()},
                state={},
                tool_call_id="event-error",
            )
            with pytest.raises(ValueError, match="event persistence unavailable"):
                await task.coroutine(runtime=runtime, prompt="工作")
            assert service.active_count == 0
        finally:
            await service.stop()
            shutdown_sandbox_provider()

    asyncio.run(run())
