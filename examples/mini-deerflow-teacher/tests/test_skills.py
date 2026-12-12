"""验证技能按需读取及真正的 create_agent 工具调用链，不需要在线模型。"""

from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from mini_deerflow.agents import make_lead_agent
from mini_deerflow.config import load_config
from mini_deerflow.skills.catalog import SkillCatalog
from mini_deerflow.tools.filesystem import create_filesystem_tools, read_file
from test_create_agent import ToolAwareFakeModel


def test_catalog_boundary_and_disabled():
    config = load_config()
    catalog = SkillCatalog(config.skills.root, ["study-notes"])
    runtime = SimpleNamespace(context={"_skills_catalog": catalog})
    assert "模块复习模板" in read_file(
        runtime, "/mnt/skills/public/study-notes/references/template.md"
    )
    for path in (
        "/mnt/skills/public/study-notes/../SKILL.md",
        "/mnt/skills/public/unknown/SKILL.md",
    ):
        with pytest.raises(PermissionError):
            catalog.read(path)
    with pytest.raises(PermissionError):
        SkillCatalog(config.skills.root, []).read(
            "/mnt/skills/public/study-notes/SKILL.md"
        )


@pytest.mark.parametrize("asynchronous", [False, True])
def test_agent_progressive_read(asynchronous):
    import asyncio

    model = ToolAwareFakeModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "read_file",
                        "args": {"path": "/mnt/skills/public/study-notes/SKILL.md"},
                        "id": "skill-1",
                    }
                ],
            ),
            AIMessage(content="完成"),
        ]
    )
    agent = make_lead_agent(model, create_filesystem_tools())
    payload = {"messages": [HumanMessage(content="整理学习笔记")]}
    context = {"user_id": "u", "thread_id": "t"}
    result = (
        asyncio.run(agent.ainvoke(payload, context=context))
        if asynchronous
        else agent.invoke(payload, context=context)
    )
    tool = next(m for m in result["messages"] if isinstance(m, ToolMessage))
    assert "复习笔记" in tool.content
    assert not any("_skills_catalog" in str(m.content) for m in result["messages"])
