"""本次 Run 的 Token 预算；对应生产 token_budget_middleware.py。

历史消息先登记为已见，只累计本次新增用量。按消息 ID 记录差额，避免重复
累计，并允许同一消息后补用量。教学版每 Run 共享一个字典 context；未实现
生产的跨图续跑和完整并发预算协调。子消费由独立中间件先回填，本模块
仍只按消息差额累计；缺失 usage 不估算为真实消费。
"""

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, HumanMessage
from mini_deerflow.subagents.usage import SOURCES_KEY

# 将内部状态放在独立键中，避免与业务 context 的 thread_id 等字段冲突。
_KEY = "_token_budget"
# 不同模型适配器可能把工具调用保存在正文块中；停止时也要清理这些入口。
_BLOCKS = {
    "tool_use",
    "function_call",
    "custom_tool_call",
    "tool_call",
    "tool_call_chunk",
}


class TokenBudgetMiddleware(AgentMiddleware):
    """模型响应后累计预算，延迟警告，超限清除工具调用并安全结束。"""

    def __init__(
        self, *, max_tokens=100000, warn_threshold=0.8, hard_stop_threshold=1.0
    ):
        """max_tokens 是累计输入加输出预算，两个 threshold 是预算比例。

        默认达到 80% 提醒收尾，达到 100% 停止继续调用工具。
        这里不是模型单次生成的 max_tokens 参数，也不是金额预算。
        """
        super().__init__()
        # bool 是 int 的子类，因此单独排除 True/False 作为预算。
        if (
            isinstance(max_tokens, bool)
            or not isinstance(max_tokens, int)
            or max_tokens <= 0
        ):
            raise ValueError("max_tokens 必须是正整数")
        if not 0 < warn_threshold < hard_stop_threshold <= 1:
            raise ValueError("要求 0 < warn_threshold  < hard_stop_threshold <= 1")
        self.max_tokens = max_tokens
        self.warn_threshold = warn_threshold
        self.hard_stop_threshold = hard_stop_threshold

    def _scope(self, runtime):
        """获取本次 Run 的统计状态；共享 Agent 实例不能共享消费计数。"""
        if not isinstance(runtime.context, dict):
            # 防止出现类型不匹配导致后续出现报错
            raise ValueError("Token 预算需要本次Run 独立的字典 context")
        # RunManager 每次执行创建新 context，图内各节点使用同一个字典。
        # seen：消息 ID → 已计入或已排除的 (input, output) 基线。
        # input/output：本次 Run 的累计消费，不是当前上下文的长度。
        # warned：是否已触发过警告；
        # pending：警告是否尚待注入模型请求。
        # setdefault 保留已有状态，因此模型进入下一步时不会重置预算。
        return runtime.context.setdefault(
            _KEY,
            {"seen": {}, "input": 0, "output": 0, "warned": False, "pending": False},
        )

    @staticmethod
    def _usage(message):
        """读取适配器报告的真实用量；未报告时不使用字符数代替。"""
        usage = message.usage_metadata or {}
        return usage.get("input_tokens", 0), usage.get("output_tokens", 0)

    def before_agent(self, state, runtime):
        """Agent 启动时排除 checkpoint 恢复的历史消费。"""
        scope = self._scope(runtime)
        # 旧消息登记基线，但不增加 input/output。后续模型请求重新携带这些
        # 历史时，新请求自身报告的 input_tokens 仍然会正常累计。
        for message in state.get("messages", []):
            if isinstance(message, AIMessage) and message.id:
                scope["seen"][message.id] = self._usage(message)

    async def abefore_agent(self, state, runtime):
        # 异步入口复用同一套内存统计逻辑，不涉及阻塞 I/O。
        self.before_agent(state, runtime)

    def after_model(self, state, runtime):
        """完整模型响应产生后计数，并返回可选的 State 更新。"""
        scope = self._scope(runtime)
        messages = state.get("messages", [])
        if not messages or not isinstance(messages[-1], AIMessage):
            return None
        # 每次扫描消息历史，而不只看末条，允许较早消息后补用量。
        # 按稳定的消息 ID 去重；没有 ID 的消息跳过，这是本课统计边界。
        for message in messages:
            if not isinstance(message, AIMessage) or not message.id:
                continue
            current = self._usage(message)
            previous = scope["seen"].get(message.id, (0, 0))
            # 新消息基线为零：全量计入；重复扫描：差额为零；用量后补：
            # 只计新增部分。max(0, ...) 防止回报值降低时倒扣累计消费。
            scope["input"] += max(0, current[0] - previous[0])
            scope["output"] += max(0, current[1] - previous[1])
            scope["seen"][message.id] = current
            # 这些子消费已包含在本消息差额中，Run 终态收据兜底不能再加。
            # 历史恢复时同样只有基线，无本次新增消费，不依赖全局调用缓存。
            scope.setdefault("child_counted", set()).update(
                message.additional_kwargs.get(SOURCES_KEY, {}).keys()
            )
        used = scope["input"] + scope["output"]
        # 发布一个统计快照，RunManager 可在最终 SSE status 中读取。
        # 缺失 usage 的消费没有计入，因此这不保证账单绝对上限。
        runtime.context["token_usage"] = {
            "input_tokens": scope["input"],
            "output_tokens": scope["output"],
            "total_tokens": used,
        }
        if used >= self.max_tokens * self.hard_stop_threshold:
            # 先检查硬停止，避免同一响应既达到停止线又只触发软警告。
            # 本次模型消费已经发生；这里阻止的是后续工具与模型步骤。
            runtime.context["stop_reason"] = "token_capped"
            message = messages[-1]
            note = "Token 用量达到安全上限，本次执行已停止继续调用工具。"
            content = message.content
            if isinstance(content, list):
                # 保留普通文本、图片等非调用块，清除待执行调用后追加说明。
                content = [
                    block
                    for block in content
                    if not isinstance(block, dict) or block.get("type") not in _BLOCKS
                ]
                content = [*content, {"type": "text", "text": note}]
            else:
                content = f"{content}\n\n{note}" if content else note
            extra = dict(message.additional_kwargs)
            # 只清空标准 tool_calls 不够：适配器可能再次发送原始调用字段。
            extra.pop("tool_calls", None)
            extra.pop("function_call", None)
            metadata = dict(message.response_metadata)
            if metadata.get("finish_reason") == "tool_calls":
                metadata["finish_reason"] = "stop"
            # model_copy 保留原消息 ID，add_messages reducer 因此替换原消息。
            # 返回局部 State 更新，而不是直接修改 state 或抛出 Run 失败异常。
            # create_agent 看到没有 tool_calls 后自然结束，不额外调用模型总结。
            return {
                "messages": [
                    message.model_copy(
                        update={
                            "content": content,
                            "tool_calls": [],
                            "invalid_tool_calls": [],
                            "additional_kwargs": extra,
                            "response_metadata": metadata,
                        }
                    )
                ]
            }
        if used >= self.max_tokens * self.warn_threshold and not scope["warned"]:
            # 此时可能还有工具调用未得到 ToolMessage，不能立刻插入警告。
            # 先登记 pending，等下一次模型请求时工具结果已经完成配对。
            scope["warned"] = True
            scope["pending"] = True
        return None

    async def aafter_model(self, state, runtime):
        # 保证 invoke 与异步 Gateway 的统计及停止行为相同。
        return self.after_model(state, runtime)

    def _request(self, request):
        """消费待发送警告，构造仅对本次模型请求有效的消息视图。"""
        scope = self._scope(request.runtime)
        pending = scope["pending"]
        scope["pending"] = False
        if pending:
            # override 不把警告写入 checkpoint；这是给模型的收尾提示，
            # 不是直接发给前端的警告事件。返回布尔值供失败时恢复 pending。
            return request.override(
                messages=[
                    *request.messages,
                    HumanMessage(
                        content="Token 预算即将耗尽，请依据已有结果完成回答。",
                        name="budget_warning",
                    ),
                ]
            ), True
        return request, False

    def wrap_model_call(self, request, handler):
        """同步包装：调用前注入警告，调用异常时恢复待发送状态。"""
        updated, injected = self._request(request)
        try:
            return handler(updated)
        except Exception:
            # 外层 LLMErrorHandlingMiddleware 可能重新执行这个包装器。
            # 恢复 pending 可确保重试仍携带提示；原异常继续向外传播。
            if injected:
                self._scope(request.runtime)["pending"] = True
            raise

    async def awrap_model_call(self, request, handler):
        """异步包装与同步逻辑一致，实际调用使用 await。"""
        # CancelledError 属于 BaseException，会自然透传，不转换为预算失败。
        updated, injected = self._request(request)
        try:
            return await handler(updated)
        except Exception:
            if injected:
                self._scope(request.runtime)["pending"] = True
            raise
