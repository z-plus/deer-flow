"""确定性验证本课预算边界，不调用远程模型。"""

from types import SimpleNamespace

from langchain_core.messages import AIMessage

from mini_deerflow.middleware.token_budget import TokenBudgetMiddleware


def message(identifier, amount, calls=None):
    return AIMessage(content="", id=identifier, tool_calls=calls or [], usage_metadata={"input_tokens": amount, "output_tokens": 0, "total_tokens": amount})


def test_budget_excludes_history_counts_deltas_and_stops():
    middleware = TokenBudgetMiddleware(max_tokens=100)
    runtime = SimpleNamespace(context={})
    old = message("old", 500)
    middleware.before_agent({"messages": [old]}, runtime)
    current = message("new", 80)
    state = {"messages": [old, current]}
    assert middleware.after_model(state, runtime) is None
    assert runtime.context["token_usage"]["total_tokens"] == 80
    middleware.after_model(state, runtime)
    assert runtime.context["token_usage"]["total_tokens"] == 80
    assert middleware._scope(runtime)["pending"] is True
    current = message("new", 100, [{"name": "add", "args": {}, "id": "call-1", "type": "tool_call"}])
    update = middleware.after_model({"messages": [old, current]}, runtime)
    assert update["messages"][0].id == "new"
    assert not update["messages"][0].tool_calls
    assert runtime.context["stop_reason"] == "token_capped"
    assert runtime.context["token_usage"]["total_tokens"] == 100
    fresh = SimpleNamespace(context={})
    middleware.before_agent({"messages": [old, current]}, fresh)
    middleware.after_model({"messages": [old, current]}, fresh)
    assert fresh.context["token_usage"]["total_tokens"] == 0
