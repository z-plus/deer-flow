"""摘要成功才提交、保留工具配对以及实际 create_agent/checkpoint 闭环。"""

from types import SimpleNamespace

from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver

from mini_deerflow.agents.thread_state import ThreadState
from mini_deerflow.middleware.summarization import SummarizationMiddleware


def test_real_graph_commits_summary_to_checkpoint():
    # 摘要模型与回答模型分开使用确定性返回，证明摘要正文没有成为最终回答。
    summarizer = FakeMessagesListChatModel(responses=[AIMessage(content="旧历史摘要")])
    middleware = SummarizationMiddleware(summarizer, trigger_tokens=1, keep_messages=1)
    graph = create_agent(model=FakeMessagesListChatModel(responses=[AIMessage(content="最终回答")]), middleware=[middleware], state_schema=ThreadState, checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "summary-test"}}
    result = graph.invoke({"messages": [HumanMessage(content="旧问题"), AIMessage(content="旧答案"), HumanMessage(content="当前问题")]}, config=config)
    assert result["summary_text"] == "旧历史摘要"
    assert [m.content for m in result["messages"]] == ["当前问题", "最终回答"]
    assert graph.get_state(config).values["summary_text"] == "旧历史摘要"


def test_failed_summary_preserves_source_and_tool_boundary():
    middleware = SummarizationMiddleware(FakeMessagesListChatModel(responses=[AIMessage(content="")]), trigger_tokens=1, keep_messages=1)
    calls = AIMessage(content="", tool_calls=[{"name": "add", "args": {}, "id": "c1", "type": "tool_call"}])
    messages = [HumanMessage(content="当前问题"), AIMessage(content="旧分析"), calls, ToolMessage(content="3", tool_call_id="c1")]
    state = {"messages": messages}
    prepared = middleware._prepare(state)
    assert calls in prepared[0] and messages[-1] in prepared[0]
    assert middleware.before_model(state, SimpleNamespace()) is None
    assert state["messages"] is messages


def test_summary_is_injected_without_mutating_state():
    middleware = SummarizationMiddleware(FakeMessagesListChatModel(responses=[AIMessage(content="摘要")]))
    class Request:
        state = {"summary_text": "旧事实"}
        messages = [HumanMessage(content="新问题")]

        def override(self, **kwargs):
            return SimpleNamespace(**kwargs)

    request = Request()
    updated = middleware._request(request)
    assert updated.messages[0].name == "summary"
    assert len(request.messages) == 1
