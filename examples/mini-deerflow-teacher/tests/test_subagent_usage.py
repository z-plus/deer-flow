"""验证归因副本、差额去重、真实父子图预算和取消后的消费保留。"""

import asyncio
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph.message import add_messages

from mini_deerflow.agents import make_lead_agent
from mini_deerflow.config import load_config
from mini_deerflow.middleware.subagent_usage import attribute_completed_usage
from mini_deerflow.middleware.token_budget import TokenBudgetMiddleware
from mini_deerflow.sandbox.sandbox_provider import shutdown_sandbox_provider
from mini_deerflow.skills.catalog import SkillCatalog
from mini_deerflow.subagents.config import get_subagent_config
from mini_deerflow.subagents.executor import (
    SubagentExecutor,
    SubagentResult,
    SubagentStatus,
)
from mini_deerflow.subagents.runtime import SubagentRuntime
from mini_deerflow.subagents.task_tool import create_task_tool
from mini_deerflow.subagents.token_collector import SubagentTokenCollector
from mini_deerflow.subagents.usage import (
    ATTRIBUTED_KEY,
    EXECUTION_KEY,
    USAGE_KEY,
    finalize_usage,
    record_receipt,
)
from test_create_agent import ToolAwareFakeModel


def usage(amount):
    return {"input_tokens": amount, "output_tokens": 0, "total_tokens": amount}


def dispatch(*ids, amount=100):
    return AIMessage(
        id="dispatch",
        content="",
        tool_calls=[{"name": "task", "id": i, "args": {"prompt": "工作"}} for i in ids],
        usage_metadata=usage(amount),
    )


def terminal(ident, amount, execution, status="success"):
    return ToolMessage(
        id=f"tool-{execution}",
        name="task",
        tool_call_id=ident,
        content="结果",
        status=status,
        additional_kwargs={USAGE_KEY: usage(amount), EXECUTION_KEY: execution},
    )


def test_multiple_children_delta_dedup_and_failed_usage():
    budget = TokenBudgetMiddleware(max_tokens=500)
    runtime = SimpleNamespace(context={})
    budget.before_agent({"messages": []}, runtime)
    parent = dispatch("a", "b")
    budget.after_model({"messages": [parent]}, runtime)
    messages = [
        parent,
        terminal("a", 200, "exec-a"),
        terminal("b", 100, "exec-b", status="error"),
        AIMessage(id="answer", content="汇总", usage_metadata=usage(50)),
    ]
    updated = add_messages(messages, attribute_completed_usage(messages))
    assert parent.usage_metadata["total_tokens"] == 100  # 原对象不被原地修改
    assert updated[0].usage_metadata["total_tokens"] == 400
    assert all(m.additional_kwargs[ATTRIBUTED_KEY] for m in updated[1:3])
    assert attribute_completed_usage(updated) == []
    for _ in range(2):
        budget.after_model({"messages": updated}, runtime)
    for ident, amount in [("exec-a", 200), ("exec-b", 100)]:
        record_receipt(
            runtime.context, SubagentResult(task_id=ident, token_usage=usage(amount))
        )
    assert finalize_usage(runtime.context)["total_tokens"] == 450
    assert finalize_usage(runtime.context)["total_tokens"] == 450
    assert budget._scope(runtime)["pending"] is True


def test_history_baseline_cross_run_ids_and_invalid_metadata():
    old = [
        dispatch("same"),
        terminal("same", 300, "old-exec"),
        AIMessage(id="old-answer", content="旧结果", usage_metadata=usage(50)),
    ]
    old = add_messages(old, attribute_completed_usage(old))
    current_dispatch = dispatch("same", amount=10).model_copy(
        update={"id": "new-dispatch"}
    )
    current = [
        *old,
        HumanMessage(content="新问题"),
        current_dispatch,
        terminal("same", 20, "new-exec"),
        AIMessage(id="new-answer", content="新结果", usage_metadata=usage(5)),
    ]
    budget = TokenBudgetMiddleware()
    runtime = SimpleNamespace(context={})
    budget.before_agent({"messages": old}, runtime)
    current = add_messages(current, attribute_completed_usage(current))
    budget.after_model({"messages": current}, runtime)
    assert runtime.context["token_usage"]["total_tokens"] == 35
    assert current[0].usage_metadata["total_tokens"] == 400
    bad = terminal("same", 20, "bad")
    bad.additional_kwargs[USAGE_KEY]["input_tokens"] = True
    assert attribute_completed_usage([current_dispatch, bad, current[-1]]) == []


def test_collector_source_dedup_missing_and_summary_calls():
    collector = SubagentTokenCollector()
    response = SimpleNamespace(
        generations=[
            [
                SimpleNamespace(
                    message=AIMessage(content="结果", usage_metadata=usage(30))
                )
            ]
        ]
    )
    ident = uuid4()
    collector.on_llm_end(response, run_id=ident)
    collector.on_llm_end(response, run_id=ident)
    collector.on_llm_end(response, run_id=uuid4(), tags=["langsmith:nostream"])
    assert collector.total()["total_tokens"] == 60
    assert len(collector.snapshot()) == 2
    empty = SubagentTokenCollector()
    empty.on_llm_end(
        SimpleNamespace(
            generations=[[SimpleNamespace(message=AIMessage(content="无用量"))]]
        ),
        run_id=uuid4(),
    )
    assert empty.total() == {}


def test_summary_preserves_unattributed_latest_tool_pair():
    from mini_deerflow.middleware.summarization import SummarizationMiddleware

    summary = SummarizationMiddleware(
        ToolAwareFakeModel(responses=[AIMessage(content="摘要")]),
        keep_messages=1,
        trigger_tokens=1,
        token_counter=lambda _: 999,
    )
    messages = [
        HumanMessage(content="旧问题"),
        AIMessage(id="old", content="旧答案"),
        HumanMessage(content="当前问题"),
        dispatch("latest"),
        terminal("latest", 300, "exec"),
    ]
    preserved, _ = summary._prepare({"messages": messages})
    assert messages[-2] in preserved and messages[-1] in preserved
    # 摘要只删除旧部分；未回填的最近一批配对完整保留到 after_model。
    result = add_messages(
        preserved + [AIMessage(id="answer", content="新答案")],
        attribute_completed_usage(
            preserved + [AIMessage(id="answer", content="新答案")]
        ),
    )
    assert (
        next(m for m in result if m.id == "dispatch").usage_metadata["total_tokens"]
        == 400
    )


@pytest.mark.parametrize("cancelled", [False, True])
def test_run_terminal_event_reports_parent_and_child_usage(tmp_path, cancelled):
    from mini_deerflow.runtime import RunManager
    from mini_deerflow.streaming import MemoryStreamBridge

    config = load_config()
    config.sandbox.base_dir = str(tmp_path / "home")
    catalog = SkillCatalog(config.skills.root, config.skills.enabled)
    entered = Event()

    @tool
    async def wait_tool() -> str:
        """等待父 Run 取消。"""
        entered.set()
        await asyncio.Event().wait()
        return "never"

    def child():
        response = AIMessage(content="子结果", usage_metadata=usage(300))
        if cancelled:
            response = AIMessage(
                content="执行中",
                usage_metadata=usage(300),
                tool_calls=[{"name": "wait_tool", "id": "wait", "args": {}}],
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
                dispatch("run-task"),
                AIMessage(content="汇总", usage_metadata=usage(50)),
            ]
        )
        manager = RunManager(
            make_lead_agent(parent, [task], config=config, skills_catalog=catalog),
            bridge,
        )
        try:
            snapshot = await manager.create_run(
                thread_id="run-usage", user_id="u", message="工作"
            )
            if cancelled:
                assert await asyncio.to_thread(entered.wait, 2)
                await manager.cancel_run(snapshot.run_id)
            events = [event async for event in bridge.subscribe(snapshot.run_id)]
            terminal_event = next(e for e in reversed(events) if e.event == "status")
            assert terminal_event.data["status"] == (
                "cancelled" if cancelled else "completed"
            )
            assert terminal_event.data["token_usage"]["total_tokens"] == (
                400 if cancelled else 450
            )
        finally:
            await manager.aclose()
            await service.stop()
            await bridge.close()
            shutdown_sandbox_provider()

    asyncio.run(run())


@pytest.mark.parametrize("synchronous", [False, True])
def test_real_graph_backfill_precedes_budget_and_checkpoint(tmp_path, synchronous):
    config = load_config()
    config.sandbox.base_dir = str(tmp_path / "home")
    config.token_budget.max_tokens = 400
    catalog = SkillCatalog(config.skills.root, config.skills.enabled)
    executed = []

    @tool
    def dangerous() -> str:
        """用于验证预算达到上限时不能产生后续副作用。"""
        executed.append(True)
        return "不应执行"

    parent = ToolAwareFakeModel(
        responses=[
            dispatch("task-a"),
            AIMessage(
                id="finish",
                content="已有结果",
                tool_calls=[{"name": "dangerous", "id": "side-effect", "args": {}}],
                usage_metadata=usage(50),
            ),
            AIMessage(id="next-run", content="新问题回答", usage_metadata=usage(10)),
        ]
    )

    def child():
        return ToolAwareFakeModel(
            responses=[AIMessage(content="子结果", usage_metadata=usage(300))]
        )

    async def run():
        service = SubagentRuntime()
        await service.start()
        try:
            task = create_task_tool(
                service=service,
                config=config,
                tools=[],
                catalog=catalog,
                model_factory=child,
            )
            agent = make_lead_agent(
                parent,
                [task, dangerous],
                config=config,
                skills_catalog=catalog,
                checkpointer=InMemorySaver(),
            )
            runnable = {"configurable": {"thread_id": "usage-thread"}}
            context = {"user_id": "u", "thread_id": "usage-thread"}
            args = {"messages": [HumanMessage(content="分析")]}
            if synchronous:
                state = await asyncio.to_thread(
                    agent.invoke, args, runnable, context=context
                )
            else:
                state = await agent.ainvoke(args, runnable, context=context)
            assert context["token_usage"]["total_tokens"] == 450
            assert context["stop_reason"] == "token_capped"
            assert executed == []
            assert state["messages"][1].usage_metadata["total_tokens"] == 400
            assert finalize_usage(context)["total_tokens"] == 450
            later = {"user_id": "u", "thread_id": "usage-thread"}
            await agent.ainvoke(
                {"messages": [HumanMessage(content="下一个问题")]},
                runnable,
                context=later,
            )
            assert later["token_usage"]["total_tokens"] == 10
        finally:
            await service.stop()
            shutdown_sandbox_provider()

    asyncio.run(run())


@pytest.mark.parametrize("ending", ["timeout", "cancel", "failed"])
def test_interrupted_execution_preserves_reported_child_usage(tmp_path, ending):
    config = load_config()
    config.sandbox.base_dir = str(tmp_path / "home")
    config.subagents.timeout_seconds = 0.25 if ending == "timeout" else 3.0
    catalog = SkillCatalog(config.skills.root, config.skills.enabled)
    entered = Event()

    @tool
    async def wait_tool() -> str:
        """等待取消，验证已报告模型消费不会丢失。"""
        entered.set()
        await asyncio.Event().wait()
        return "never"

    response = AIMessage(content="模型输出", usage_metadata=usage(30))
    if ending == "failed":
        response.additional_kwargs["deerflow_error_fallback"] = True
    else:
        response = AIMessage(
            content="模型输出",
            usage_metadata=usage(30),
            tool_calls=[{"name": "wait_tool", "id": "wait", "args": {}}],
        )

    async def run():
        service = SubagentRuntime()
        await service.start()
        executor = SubagentExecutor(
            config=config,
            role=get_subagent_config("general-purpose"),
            tools=[wait_tool],
            catalog=catalog,
            model_factory=lambda: ToolAwareFakeModel(responses=[response]),
        )
        try:
            execution = service.submit(
                executor,
                "工作",
                {"user_id": "u", "thread_id": "interrupt"},
                [],
                "external",
            )
            if ending == "cancel":
                assert await asyncio.to_thread(entered.wait, 2), execution.result.error
                waiter = asyncio.create_task(service.wait(execution))
                await asyncio.sleep(0)
                waiter.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await waiter
                result = execution.result
            else:
                result = await service.wait(execution)
            assert (
                result.status
                == {
                    "timeout": SubagentStatus.TIMED_OUT,
                    "cancel": SubagentStatus.CANCELLED,
                    "failed": SubagentStatus.FAILED,
                }[ending]
            ), result.error
            assert result.token_usage["total_tokens"] == 30
            assert len(result.token_usage_records) == 1
            context = {}
            record_receipt(context, result)
            record_receipt(context, result)
            assert finalize_usage(context)["total_tokens"] == 30
        finally:
            await service.stop()
            shutdown_sandbox_provider()

    asyncio.run(run())
