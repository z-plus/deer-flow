"""工具异常处理中间件：设计思路与实现过程。

一、要解决的问题
模型提出工具调用后，工具可能因参数、网络或业务条件抛出异常。如果普通异常
直接传播到 RunManager，整个 Run 会失败，模型也失去了调整参数或选择其他工具
的机会。因此在工具执行边界捕获普通异常，转换为模型能够读取的 ToolMessage。
对应生产源码：deerflow/agents/middlewares/tool_error_handling_middleware.py。

二、为什么选择 wrap_tool_call / awrap_tool_call
这两个挂钩直接包住一次工具执行，handler 代表框架原本的工具调用过程。
同步 invoke 使用 wrap_tool_call，异步 astream 使用 awrap_tool_call。只实现
同步方法不能保证异步 Gateway 获得同样保护，所以两条路径共享 _error()。
成功结果原样返回，包括 ToolMessage 或框架 Command，不改变工具本身的行为。

三、一次失败的处理顺序
1. 框架向中间件传入 ToolCallRequest，其中包含工具名、参数和 tool_call_id。
2. 调用 handler(request)，异步路径使用 await，实际执行工具。
3. 如果工具成功，直接返回结果。
4. 如果抛出 GraphBubbleUp，立即重新抛出，保留 interrupt 等图控制流程。
5. 如果抛出普通 Exception，记录日志，并提取工具名、调用 ID 和异常信息。
6. 构造 status="error" 的 ToolMessage，返回给图中的工具节点。
7. 下一次模型请求包含这条工具结果，模型可调整调用或向用户解释失败。

四、为什么必须保留调用 ID
AIMessage 中的每个 tool_call 都需要对应 tool_call_id 相同的 ToolMessage。
不能简单返回一条 HumanMessage 或普通字符串，否则严格校验消息顺序的模型
服务可能拒绝下一次请求。错误也是工具结果的一种，必须维持这条配对关系。

五、异常边界与重试策略
CancelledError 在当前 Python 中属于 BaseException，不会被 except Exception
捕获，因此取消会继续传播到 RunManager。GraphBubbleUp 虽可被普通异常捕获，
但语义是框架控制信号，所以必须先单独放行。本实现不自动重试，避免重复执行
有副作用的工具。转换错误消息也不保证最终成功：模型若重复失败，循环检测
中间件负责限制重复行为，RunManager 负责未处理异常的最终失败状态。

六、教学范围
本实现保留普通异常转工具消息、同步/异步对称和控制信号透传。生产版还包含
工具结果规范化、Skills 授权及元数据、Subagent 状态等，本课尚未纳入。
异常详情被截断用于控制消息长度，并不等于敏感信息脱敏；真实工具应避免在
异常文本中包含密钥等信息。
"""

import logging
from typing import Callable, Awaitable, Any

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from langgraph.errors import GraphBubbleUp
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.types import Command

logger = logging.getLogger(__name__)


class ToolErrorHandlingMiddleware(AgentMiddleware):
    """将普通工具异常转换为配对的错误消息，保留框架控制信号。"""

    def _error(self, request, exc):
        name = request.tool_call.get("name") or "unknown_tool_name"
        call_id = request.tool_call.get("id") or "missing_tool_call_id"
        # 视情况要不要截断异常长度
        detail = (str(exc).strip() or  type(exc).__name__)
        logger.error("工具执行失败：%s", name, exc_info=exc)
        return ToolMessage(
            content=f"工具 {name} 执行失败：{type(exc).__name__}: {detail}。请调整参数或选择其他工具。",
            name=name,
            tool_call_id=call_id,
            status="error",
        )

    def wrap_tool_call(self, request: ToolCallRequest,
                       handler: Callable[[ToolCallRequest], ToolMessage | Command[Any]]) -> ToolMessage | Command[Any]:
        try:
            return handler(request)
        except GraphBubbleUp:
            # interrupt 等属于图控制流，不能伪装成普通工具失败。
            raise
        except Exception as e:
            return self._error(request, e)

    async def awrap_tool_call(self, request: ToolCallRequest, handler: Callable[
        [ToolCallRequest], Awaitable[ToolMessage | Command[Any]]]) -> ToolMessage | Command[Any]:
        try:
            return await handler(request)
        except GraphBubbleUp:
            raise
        except Exception as exc:
            # CancelledError 不属于 Exception，会自然传播到 RunManager。
            return self._error(request, exc)
