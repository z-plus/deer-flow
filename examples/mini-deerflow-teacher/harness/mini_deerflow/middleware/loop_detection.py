"""重复工具调用检测中间件：设计思路与实现过程。

一、要解决的问题与生产映射
Agent 可能反复请求相同工具和参数，却没有取得进展。单纯限制模型调用次数
不能区分正常多步工作和重复行为。本实现参照 DeerFlow 的
deerflow/agents/middlewares/loop_detection_middleware.py，检测滑动窗口内
相同的工具调用集合；先向模型警告，再在安全上限处终止工具循环。

二、检测依据
after_model / aafter_model 在模型完整响应生成后读取 AIMessage.tool_calls。
每次响应的调用集合被规范化为由工具名、参数组成的 JSON 字符串；忽略每次
都会变化的调用 ID。排序参数键，并排序调用集合，使键顺序和并行调用排列
不影响判定。deque 只保留最近 window_size 次带工具调用的模型响应，统计
当前集合在这个窗口内的出现次数，而不是统计整个会话的消息数。

三、运行状态如何隔离
同一个编译后的 Agent 会服务多个 Run，因此不能在中间件实例上放一份共享
调用历史。本课把 history、pending、warned 放在 runtime.context 的独立键中。
RunManager 为每个 Run 创建新字典，图内各节点共享这份 context；它不写入
checkpoint，所以同一 thread 的下一轮用户请求不会继承上一轮检测预算。
before_agent 初始化状态，after_agent 清除尚未消费的警告。独立调用本 Agent
时也必须为每次执行提供新的字典 context，不要跨 Run 复用同一个字典。

四、达到警告阈值的处理过程
1. after_model 记录本次集合，发现次数达到 warn_threshold，设置 pending。
2. 此时不插入任何新消息，先让工具节点生成与 tool_calls 配对的 ToolMessage。
3. 下一次 wrap_model_call / awrap_model_call 检查 pending。
4. 在请求消息末尾追加 name="loop_warning" 的 HumanMessage，然后调用模型。
5. 若模型请求抛出普通异常，恢复 pending，允许上层重试时再次注入警告。
warned 防止窗口内同一集合每次出现都重复警告；集合退出窗口后会被移除。

五、为什么警告要延迟注入
after_model 发生在工具节点执行之前。如果此时把警告插在 AIMessage(tool_calls)
与 ToolMessage 之间，会破坏模型服务要求的调用/结果顺序。等到下一次模型
请求再追加警告，可保证工具结果已全部配对，也不会修改模型原有的话。

六、达到停止阈值的处理过程
达到 hard_limit 后，不抛出执行失败异常，而是替换最后一条 AIMessage：
清除结构化 tool_calls、invalid_tool_calls、additional_kwargs 中的原始调用，
以及 content 中的工具调用块，并追加停止说明。保留消息 ID，使 State 的
消息 reducer 替换原消息。修正 finish_reason 后，Agent 发现已无工具调用，
便自然结束，不再进入工具节点。同时向 context 写入 stop_reason=loop_capped，
供 RunManager 区分受保护结束与普通完成；该字段不是自动写入 HTTP 响应的。

七、同步、异步和边界
同步/异步挂钩共用检测逻辑，适用于教学 Gateway 的异步执行。默认三次警告、
五次停止，窗口大小二十；构造时要求 1 <= 警告阈值 < 停止阈值 <= 窗口大小。
检测点在完整模型响应后，因此底层 messages 流可能已经向客户端发送过原始
调用片段；界面是否展示最终受保护状态，还需要运行层显式发布相关事件。

八、教学范围
本课覆盖相同调用集合的滑动窗口检测、延迟警告、工具调用表面清理和自然终止。
生产版还包含工具类型频率层、文件工具参数归一化、审计、跨图续跑作用域与
并发保护。本实现不是这些生产能力的替代；参数持续变化的循环可能无法被
本课的相同集合判定捕获，后续需要增加工具频率和 Token 等其他保护层。
"""

import json
from collections import deque
from typing import Callable, Awaitable, Any

from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse, ExtendedModelResponse
from langchain.agents.middleware.types import StateT, ResponseT
from langchain_core.messages import HumanMessage, ToolMessage, AIMessage
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.runtime import Runtime
from langgraph.types import Command
from langgraph.typing import ContextT

_KEY = "_teacher_loop_detection"
_WARNING = "检测到重复工具调用，请停止重复操作，依据已有结果完成回答；无法完成时说明原因。"
_STOP = "重复工具调用达到安全上限，本次执行已停止继续调用工具。"
_TOOL_BLOCKS = {"tool_use", "function_call", "custom_tool_call", "tool_call", "tool_call_chunk"}


class LoopDetectionMiddleware(AgentMiddleware):
    """在滑动窗口内计数相同调用集合，先警告，再移除调用并结束。"""

    def __init__(self, *, warn_threshold=3, hard_limit=5, window_size=20):
        super().__init__()
        if any(isinstance(v, bool) or not isinstance(v, int) for v in (warn_threshold, hard_limit, window_size)):
            raise ValueError("循环检测阈值必须是整数")
        if not 1 <= warn_threshold < hard_limit <= window_size:
            raise ValueError("要求 1 <= 警告阈值 < 停止阈值 <= 窗口大小")
        # 警告阈值
        self.warn_threshold = warn_threshold
        # 硬限制
        self.hard_limit = hard_limit
        # 滑动窗口大小
        self.window_size = window_size

    def _scope(self, runtime):
        # 设置当前工具调用的loop循环检测
        if not isinstance(runtime.context, dict):
            raise ValueError("loop检查的字典存入 context，以隔离每次 Run 的检测状态")
        return runtime.context.setdefault(_KEY, {"history": deque(maxlen=self.window_size), "pending": False, "warned": set()})


    def before_agent(self, state, runtime):
        self._scope(runtime)


    async def abefore_agent(self, state, runtime):
        self.before_agent(state, runtime)

    def after_model(self, state: StateT, runtime: Runtime[ContextT]) -> dict[str, Any] | None:
        # 获取模型最后一条消息，判断是否调用工具
        message =state["messages"][-1]
        if not getattr(message, "tool_calls", None):
            return None
        scope = self._scope(runtime)
        # 排序使字典键顺序和并行调用排列不影响判定；调用 ID 不参与比较。
        calls = [json.dumps({"name": call["name"], "args": call["args"]}, sort_keys=True, ensure_ascii=False, default=str) for call in message.tool_calls]
        key = json.dumps(sorted(calls))
        scope["history"].append(key)

        # 取 warned和history的并集，存入到warned中，这些历史工具调用已经出现在了窗口中， 作为警告信息,不再出现的去掉
        scope["warned"].intersection_update(scope["history"])

        # 获取 history中出现key的次数
        count = scope["history"].count(key)
        # 如果key的出现次数大于 hard_limit，则阻止loop
        if count >= self.hard_limit:
            # 工具循环上限标志
            runtime.context["stop_reason"] = "loop_capped"
            # 同时清除结构化调用、原始调用和内容块中的调用，避免下一轮会话
            # 留下没有 ToolMessage 配对的调用。保留消息 ID，让 reducer 替换原消息。
            content = message.content
            if isinstance(content, list):
                # 这里需要判断是非并发调用工具之类的情况
                # 如果content是list，则把工具信息提取出来，封装为content，后续格式化为字符串，给模型，让模型和用户知道调用工具超出上限
                content = [b for b in content if not isinstance(b, dict) or b.get("type") not in _TOOL_BLOCKS]
                content = [*content, {"type": "text", "text": _STOP}]
            else:
                content = f"{content}\n\n{_STOP}" if content else _STOP

            extra = dict(message.additional_kwargs)
            # pop过滤掉工具的调用信息
            extra.pop("tool_calls", None)
            extra.pop("function_call", None)
            metadata = dict(message.response_metadata)
            # 将调用工具的reason改为正常stop
            if metadata.get("finish_reason") == "tool_calls":
                metadata["finish_reason"] = "stop"
            # 插入定义好的工具重复调用上限的message
            # content 通常是字符串，也可能是多模态内容块列表。
            # LangChain 标准化后的工具调用列表
            # {
            #     "name": "get_weather",
            #     "args": {"city": "Beijing"},
            #     "id": "call_123",
            #     "type": "tool_call"
            # }
            # invalid_tool_calls:保存解析失败的工具调用。
            # additional_kwargs: extra 保存额外的、通常与具体模型供应商有关的原始数据。例如某些模型会在这里存放原始 tool_calls、函数调用信息或其他非标准字段。
            # response_metadata: metadata 模型响应的附加信息。 常见内容包括模型名称、结束原因、响应头、日志概率和 token 统计等，例如：
            # metadata = {
            #     "model_name": "gpt-4.1",
            #     "finish_reason": "stop"
            # }
            replacement = message.model_copy(update={"content": content, "tool_calls": [], "invalid_tool_calls": [], "additional_kwargs": extra, "response_metadata": metadata})

            return {"messages": [replacement]}

        if count >= self.warn_threshold and key not in scope["warned"]:
            scope["warned"].add(key)
            scope["pending"] = True

        return None

    async def aafter_model(self, state: StateT, runtime: Runtime[ContextT]) -> dict[str, Any] | None:
        return self.after_model(state, runtime)


    def _request(self, request):
        scope = self._scope(request.runtime)
        if not scope["pending"]:
            return request, False
        scope["pending"] = False
        return request.override(messages=[*request.messages, HumanMessage(content=_WARNING, name="loop_warning")]), True

    # 下一次模型调用前，把循环警告注入给模型。
    def wrap_model_call(self, request, handler):
        updated, injected = self._request(request)
        try:
            return handler(updated)
        except Exception:
            # 如果注入消息失败，重新将 tool loop pending 处理设置为 true
            if injected:
                self._scope(request.runtime)["pending"] = True
            raise

    async def awrap_model_call(self, request, handler):
        updated, injected = self._request(request)
        try:
            return await handler(updated)
        except Exception:
            if injected:
                self._scope(request.runtime)["pending"] = True
            raise

    def after_agent(self, state: StateT, runtime: Runtime[ContextT]) -> dict[str, Any] | None:
        self._scope(runtime)["pending"] = False

    async def aafter_agent(self, state: StateT, runtime: Runtime[ContextT]) -> dict[str, Any] | None:
        self.after_agent(state, runtime)
