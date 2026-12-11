"""对齐作业后验证实际 RunManager 完成事件，不请求远程模型。"""

from datetime import UTC, datetime

from langchain_core.messages import AIMessage

from mini_deerflow.runtime import RunManager, RunSnapshot, RunStatus


def test_completed_event_contains_usage_and_fallback():
    class Agent:
        async def astream(self, input, *, config, context, stream_mode):
            assert stream_mode == ["messages", "values"]
            context["token_usage"] = {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}
            message = AIMessage(content="额度不足", additional_kwargs={"deerflow_error_fallback": True, "error_reason": "quota", "error_type": "ProviderError"})
            yield "messages", (message, {})
            yield "values", {"messages": [message]}

    class Bridge:
        def __init__(self):
            self.events = []

        async def publish(self, run_id, event, data):
            self.events.append((event, data))

        async def publish_end(self, run_id):
            self.events.append(("end", {}))

    bridge = Bridge()
    manager = RunManager(Agent(), bridge)
    now = datetime.now(UTC)
    manager._runs["r"] = RunSnapshot(run_id="r", thread_id="t", user_id="u", status=RunStatus.QUEUED, created_at=now, updated_at=now)
    # 此检查只驱动无等待的假依赖，关闭延迟清理以免依赖 Windows socket 事件循环。
    manager._schedule_cleanup = lambda run_id: None
    coroutine = manager._execute("r", "问题")
    try:
        coroutine.send(None)
    except StopIteration:
        pass
    else:
        coroutine.close()
        raise AssertionError("假依赖不应产生外部等待")
    completed = next(data for event, data in bridge.events if event == "status" and data["status"] == "completed")
    assert completed["token_usage"]["total_tokens"] == 12
    assert completed["model_error"]["reason"] == "quota"
    assert completed["final_content"] == "额度不足"
    assert bridge.events[-1][0] == "end"
