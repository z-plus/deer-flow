"""真实图的加载、拦截与 checkpoint 恢复；假模型刻意调用被过滤工具。"""

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver

from mini_deerflow.agents import make_lead_agent
from mini_deerflow.config import load_config
from mini_deerflow.skills.catalog import SkillCatalog
from mini_deerflow.skills.middleware import SkillToolPolicyMiddleware
from mini_deerflow.skills.tool_policy import allowed_names, parse_allowed_tools
from mini_deerflow.tools.filesystem import create_filesystem_tools
from test_create_agent import ToolAwareFakeModel


def test_policy_union_and_parser():
    config = load_config()
    skill = SkillCatalog(config.skills.root, config.skills.enabled).skills[
        "study-notes"
    ]
    assert allowed_names([replace(skill, allowed_tools=None)]) is None
    assert allowed_names([replace(skill, allowed_tools=())]) == {"read_file"}
    assert allowed_names(
        [
            replace(skill, allowed_tools=("write_file",)),
            replace(skill, allowed_tools=("add",)),
            replace(skill, allowed_tools=None),
        ]
    ) == {"read_file", "write_file", "add"}
    assert parse_allowed_tools("Read Write Bash(git status)") == (
        "read_file",
        "write_file",
        "Bash(git status)",
    )
    assert parse_allowed_tools(["Read"]) == ("Read",)
    for raw in (42, [1], [""], "Bash(git status", 'Read "missing'):
        with pytest.raises(ValueError):
            parse_allowed_tools(raw)


@pytest.mark.parametrize("asynchronous", [False, True])
def test_policy_activation_enforcement_and_checkpoint(asynchronous):
    executed = []

    @tool
    def forbidden_tool() -> str:
        """记录副作用，必须被技能策略挡住。"""
        executed.append(True)
        return "不应执行"

    def call(name, args, ident):
        return AIMessage(
            content="", tool_calls=[{"name": name, "args": args, "id": ident}]
        )

    model = ToolAwareFakeModel(
        responses=[
            call(
                "read_file", {"path": "/mnt/skills/public/study-notes/SKILL.md"}, "load"
            ),
            call("forbidden_tool", {}, "blocked"),
            AIMessage(content="完成"),
            call("forbidden_tool", {}, "restored"),
            AIMessage(content="完成恢复"),
        ]
    )
    agent = make_lead_agent(
        model,
        [*create_filesystem_tools(), forbidden_tool],
        checkpointer=InMemorySaver(),
    )
    runnable = {"configurable": {"thread_id": "policy-thread"}}
    context = {"user_id": "u", "thread_id": "policy-thread"}

    async def run():
        first = await agent.ainvoke(
            {"messages": [HumanMessage(content="整理笔记")]}, runnable, context=context
        )
        second = await agent.ainvoke(
            {"messages": [HumanMessage(content="继续")]},
            runnable,
            context=dict(context),
        )
        return first, second

    if asynchronous:
        first, second = asyncio.run(run())
    else:
        first = agent.invoke(
            {"messages": [HumanMessage(content="整理笔记")]}, runnable, context=context
        )
        second = agent.invoke(
            {"messages": [HumanMessage(content="继续")]},
            runnable,
            context=dict(context),
        )
    assert executed == []
    assert first["skill_context"][0]["name"] == "study-notes"
    assert second["skill_context"] == first["skill_context"]
    errors = [
        m
        for m in second["messages"]
        if isinstance(m, ToolMessage) and m.status == "error"
    ]
    assert [m.tool_call_id for m in errors] == ["blocked", "restored"]
    assert "forbidden_tool" not in model.bound_tool_names


def test_failed_or_resource_read_does_not_activate():
    config = load_config()
    catalog = SkillCatalog(config.skills.root, config.skills.enabled)
    middleware = SkillToolPolicyMiddleware(catalog)
    resource_request = SimpleNamespace(
        tool_call={
            "name": "read_file",
            "args": {"path": "/mnt/skills/public/study-notes/references/template.md"},
            "id": "resource",
        },
        state={},
    )
    resource_result = middleware.wrap_tool_call(
        resource_request,
        lambda _: ToolMessage(content="正常资源", tool_call_id="resource"),
    )
    assert "skill_context_entry" not in resource_result.additional_kwargs
    # 新 thread 没有加载记录，不能被另一个 thread 的策略污染。
    assert middleware._allowed({}) is None
    for path in (
        "/mnt/skills/public/study-notes/SKILL.md",
        "/mnt/skills/public/study-notes/references/template.md",
    ):
        request = SimpleNamespace(
            tool_call={"name": "read_file", "args": {"path": path}, "id": "read"},
            state={},
        )
        result = middleware.wrap_tool_call(
            request,
            lambda _: ToolMessage(content="失败", tool_call_id="read", status="error"),
        )
        assert "skill_context_entry" not in result.additional_kwargs
    # 摘要已删消息时，独立的持久化引用仍能限制工具；提示仅做请求级注入。
    state = {
        "messages": [],
        "skill_context": [
            {"name": "study-notes", "path": catalog.skills["study-notes"].virtual_path}
        ],
    }
    assert middleware.before_model(state, None) is None
    assert "bash" not in middleware._allowed(state)
