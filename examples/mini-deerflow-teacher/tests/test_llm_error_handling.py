from types import SimpleNamespace

from langchain_core.messages import AIMessage
from langgraph.errors import GraphBubbleUp

from mini_deerflow.middleware.llm_error_handling import LLMErrorHandlingMiddleware


class ProviderError(Exception):
    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def test_transient_error_retries_then_succeeds():
    middleware = LLMErrorHandlingMiddleware(max_attempts=3, base_delay_seconds=0)
    attempts = 0

    def handler(_request):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise ProviderError("server busy", status_code=503)
        return AIMessage(content="ok")

    assert middleware.wrap_model_call(SimpleNamespace(), handler).content == "ok"
    assert attempts == 3


def test_quota_error_does_not_retry_and_returns_fallback():
    middleware = LLMErrorHandlingMiddleware(max_attempts=3, base_delay_seconds=0)
    attempts = 0

    def handler(_request):
        nonlocal attempts
        attempts += 1
        raise ProviderError("insufficient_quota", status_code=429)

    result = middleware.wrap_model_call(SimpleNamespace(), handler)
    assert attempts == 1
    assert result.additional_kwargs["deerflow_error_fallback"] is True
    assert result.additional_kwargs["error_reason"] == "quota"


def test_empty_response_only_retries_once_per_run():
    middleware = LLMErrorHandlingMiddleware(max_attempts=3, base_delay_seconds=0)
    request = SimpleNamespace(runtime=SimpleNamespace(context={}))
    attempts = 0

    def handler(_request):
        nonlocal attempts
        attempts += 1
        return AIMessage(content="", response_metadata={"finish_reason": "stop"})

    result = middleware.wrap_model_call(request, handler)
    assert attempts == 2
    assert result.additional_kwargs["error_reason"] == "empty_response"


def test_graph_control_signal_is_not_converted():
    middleware = LLMErrorHandlingMiddleware(base_delay_seconds=0)

    def handler(_request):
        raise GraphBubbleUp()

    try:
        middleware.wrap_model_call(SimpleNamespace(), handler)
    except GraphBubbleUp:
        pass
    else:
        raise AssertionError("GraphBubbleUp 应继续传播")


def test_async_path_matches_sync_behavior():
    middleware = LLMErrorHandlingMiddleware(max_attempts=2, base_delay_seconds=0)
    attempts = 0

    async def handler(_request):
        nonlocal attempts
        attempts += 1
        raise ProviderError("temporarily unavailable", status_code=503)

    # Windows 受限环境可能无法创建 asyncio 自唤醒 socket。这里直接
    # 驱动协程；asyncio.sleep(0) 会产生一次可控的让出，语义仍是异步路径。
    coroutine = middleware.awrap_model_call(SimpleNamespace(), handler)
    while True:
        try:
            coroutine.send(None)
        except StopIteration as completed:
            result = completed.value
            break
    assert attempts == 2
    assert result.additional_kwargs["error_reason"] == "transient"
