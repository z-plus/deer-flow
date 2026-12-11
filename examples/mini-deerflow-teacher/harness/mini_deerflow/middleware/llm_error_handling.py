"""模型错误处理中间件。

对应生产源码：
``deerflow/agents/middlewares/llm_error_handling_middleware.py``。

本课保留生产实现的核心语义：只重试短暂性错误，认证和额度
错误立即返回面向用户的 AIMessage，重试耗尽也不让整个 Run 崩溃。
GraphBubbleUp 和 asyncio.CancelledError 仍然透传。空响应在写入 State 前
转换为可重试错误，且每个 Run 最多自动重试一次。

生产版的进程级并发限制、熔断器、Retry-After 解析和供应商特殊错误
分类尚未纳入本课。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

from langchain.agents.middleware import AgentMiddleware, ModelResponse, ExtendedModelResponse
from langchain.agents.middleware.types import ModelCallResult, ModelRequest, ResponseT
from langchain_core.messages import AIMessage
from langgraph.errors import GraphBubbleUp
from langgraph.typing import ContextT

_EMPTY_RETRY_KEY = "_empty_response_retried"
_RETRIABLE_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 529}
_TRANSIENT_TEXT = ("timeout", "connection", "temporarily unavailable", "server busy", "overloaded", "rate limit", "服务繁忙", "稍后重试")
_AUTH_TEXT = ("unauthorized", "authentication", "invalid api key", "forbidden", "permission denied", "未授权")
_QUOTA_TEXT = ("insufficient_quota", "quota", "billing", "credit", "余额不足", "额度不足")


class EmptyModelResponseError(RuntimeError):
    """模型正常结束，但没有产生可持久化内容。"""


def _last_ai_message(result: ModelCallResult) -> AIMessage | None:
    """
        发挥最后一条大模型的消息
    """
    if isinstance(result, AIMessage):
        return result
    messages = getattr(result, "result", None)
    if isinstance(messages, list):
        return next((message for message in reversed(messages) if isinstance(message, AIMessage)), None)
    return None

def _raise_for_empty_response(result: ModelCallResult) -> None:
    """
        调用模型如果返回的是空字符串，需要的特别处理
    """
    message = _last_ai_message(result)
    if message is None:
        raise EmptyModelResponseError("模型没有返回消息")
    if message.tool_calls:
        return
    content = message.content
    has_content = bool(content.strip()) if isinstance(content, str) else bool(content)
    finish_reason = message.response_metadata.get("finish_reason")
    if not has_content and finish_reason in (None, "", "stop", "end_turn"):
        raise EmptyModelResponseError("模型返回了空响应")

def _status_code(exc: Exception) -> int | None:
    value = getattr(exc, "status_code", None)
    if isinstance(value, int):
        return value
    response = getattr(exc, "response", None)
    value = getattr(response, "status_code", None)
    return value if isinstance(value, int) else None

def _classify(exc: Exception) -> tuple[bool, str]:
    if isinstance(exc, EmptyModelResponseError):
        return True, "empty_response"

    detail = str(exc).lower()
    code = str(getattr(exc, "code", "")).lower()
    combined = f"{detail} {code}"
    if any(marker in combined for marker in _QUOTA_TEXT):
        return False, "quota"
    if any(marker in combined for marker in _AUTH_TEXT):
        return False, "auth"
    if _status_code(exc) in _RETRIABLE_STATUS or any(marker in combined for marker in _TRANSIENT_TEXT):
        return True, "transient"
    if type(exc).__name__ in {"APITimeoutError", "APIConnectionError", "ReadTimeout", "ConnectTimeout", "ReadError"}:
        return True, "transient"
    return False, "generic"


def _empty_retry_allowed(request: ModelRequest) -> bool:
    context = getattr(getattr(request, "runtime", None), "context", None)
    if not isinstance(context, dict):
        return True
    if context.get(_EMPTY_RETRY_KEY):
        return False
    context[_EMPTY_RETRY_KEY] = True
    return True


def _fallback(exc: Exception, reason: str) -> AIMessage:
    """不再进行重试时，返回的信息"""
    messages = {
        "auth": "模型服务认证失败，请检查 API Key 或模型权限。",
        "quota": "模型服务额度不足，请检查账户余额或配额。",
        "transient": "模型服务暂时不可用，自动重试后仍未恢复，请稍后继续。",
        "empty_response": "模型连续返回空响应，请继续对话或更换模型。",
        "generic": "模型调用失败，请检查模型配置后重试。",
    }
    return AIMessage(
        content=messages[reason],
        additional_kwargs={
            "deerflow_error_fallback": True,
            "error_reason": reason,
            "error_type": type(exc).__name__,
            "error_detail": str(exc) or type(exc).__name__,
        },
    )


class LLMErrorHandlingMiddleware(AgentMiddleware):
    """对短暂性模型错误进行有界重试，最终返回可见的助手降级消息。"""

    def __init__(self, *, max_attempts: int = 3, base_delay_seconds: float = 0.25):
        super().__init__()
        if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts < 1:
            raise ValueError("最大尝试次数 max_attempts 必须是正整数")
        if base_delay_seconds < 0:
            raise ValueError("基础延迟秒数 base_delay_seconds 不能小于 0")
        self.max_attempts = max_attempts
        self.base_delay_seconds = base_delay_seconds


    def _can_retry(self, request: ModelRequest, exc: Exception, attempt: int, retriable: bool, reason: str) -> bool:
        if not retriable or attempt >= self.max_attempts:
            return False
        return reason != "empty_response" or _empty_retry_allowed(request)


    def wrap_model_call(self, request: ModelRequest[ContextT],
                        handler: Callable[[ModelRequest[ContextT]], ModelResponse[ResponseT]]) -> ModelResponse[
                                                                                                      ResponseT] | AIMessage | \
                                                                                                  ExtendedModelResponse[
                                                                                                      ResponseT]:
        # 尝试次数
        attempt = 1
        while True:
            try:
                # 模型调用
                response = handler(request)
                _raise_for_empty_response(response)
                return response
            except GraphBubbleUp:
                # langchain的正常错误退出
                raise
            except Exception as e:
                # 其他我们需要抛出的错误处理逻辑
                # 1、对错误进行分类
                retriable, reason = _classify(e)
                if not self._can_retry(request, e, attempt, retriable, reason):
                    return _fallback(e, reason)
                time.sleep(self.base_delay_seconds * 2 ** (attempt - 1))
                attempt += 1

    async def awrap_model_call(self, request: ModelRequest[ContextT],
                               handler: Callable[[ModelRequest[ContextT]], Awaitable[ModelResponse[ResponseT]]]) -> \
    ModelResponse[ResponseT] | AIMessage | ExtendedModelResponse[ResponseT]:
        attempt = 1
        while True:
            try:
                result = await handler(request)
                _raise_for_empty_response(result)
                return result
            except GraphBubbleUp:
                raise
            except Exception as exc:
                retriable, reason = _classify(exc)
                if not self._can_retry(request, exc, attempt, retriable, reason):
                    return _fallback(exc, reason)
                await asyncio.sleep(self.base_delay_seconds * 2 ** (attempt - 1))
                attempt += 1
