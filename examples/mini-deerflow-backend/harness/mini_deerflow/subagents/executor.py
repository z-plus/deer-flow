"""子 Agent 的构建、执行、步骤采集与资源清理。

例：父工具委派“计算1+2”，本文件执行：
    1. 用模型工厂在子循环创建客户端，组装 create_agent。
    2. 给子图输入 HumanMessage("计算1+2")，不复制父聊天历史。
    3. 子图先产生 AIMessage(add 调用)，再产生 ToolMessage("3")，最后回答。
    4. astream(values) 每次返回状态，capture_progress 提取其中的新步骤。
    5. 父工具并行读取 snapshot_progress，发布用户能看到的 task_running。
    6. 子图结束，finally 释放子租约、关闭客户端，发布最终用量快照。
    7. 外层 SubagentRuntime 才确定终态、通知父工具执行真正结束。

这里的“发布用量快照”是更新结果对象，不是直接发布 SSE。
步骤采集与 TokenCollector 分工不同：前者记录做了什么，后者记录模型报告
花了多少；不能根据步骤条数估算消费，也不能把显示截断当成上下文压缩。

对应生产 subagents/executor.py；不手写模型工具循环，不复制父模型客户端跨循环。
父上下文只传身份和已加载技能引用，不传 Sandbox 租约或预算字典。
"""

from dataclasses import asdict, dataclass, field
import asyncio
from enum import StrEnum
from uuid import uuid4
from copy import deepcopy
from threading import RLock

from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.errors import GraphRecursionError

from mini_deerflow.agents.thread_state import ThreadState
from mini_deerflow.middleware.sandbox_middleware import release_runtime_sandbox
from mini_deerflow.middleware.token_budget import _BLOCKS
from mini_deerflow.runtime.cancellation import await_drained
from mini_deerflow.subagents.token_collector import SubagentTokenCollector
from mini_deerflow.subagents.step_events import StepCollector


class SubagentStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"


@dataclass
class SubagentResult:
    # 服务端 ID 管执行；外部 tool_call_id 只配对消息，不能作为全局执行身份。
    task_id: str = field(default_factory=lambda: uuid4().hex)
    external_task_id: str = ""
    status: SubagentStatus = SubagentStatus.PENDING
    result: object = None
    error: str | None = None
    stop_reason: str | None = None
    token_usage: dict = field(default_factory=dict)
    token_usage_records: list[dict] = field(default_factory=list)

    def __post_init__(self):
        # 私有运行对象不作为 dataclass 字段，payload/asdict 不会序列化锁。
        # 子循环写，父工具读；锁内只做快照，不在持锁时执行 await 或 I/O。
        self._progress_lock = RLock()
        self._steps = StepCollector()

    def capture_progress(self, messages, usage, max_chars):
        """子循环写入：在短锁内合并新步骤，并替换累计用量快照。

        例如 usage 从10变30，表示本次子执行累计30，不是再增加30。
        这里只进行内存处理，没有 await；锁不能覆盖模型、工具或数据库 I/O。
        """
        with self._progress_lock:
            self._steps.capture(messages, max_chars)
            self.token_usage = dict(usage)

    def snapshot_progress(self):
        """父工具读取：返回全部步骤副本及当前累计用量，锁内不发事件。

        返回全部步骤不代表全部重发；TaskProgress.cursor 决定从哪里继续发。
        深拷贝避免父发布方修改字典时影响子执行已采集的内容。
        """
        with self._progress_lock:
            return deepcopy(self._steps.steps), dict(self.token_usage)

    def publish_usage(self, records, usage):
        """清理后保存最终采集结果；取消/超时也保留先前已报告的模型消费。"""
        with self._progress_lock:
            self.token_usage_records = records
            self.token_usage = usage

    def finish(self, status, *, error=None):
        # 所有写入发生在子事件循环：终态只确定一次，取消不能覆盖成功。
        if self.status in (SubagentStatus.PENDING, SubagentStatus.RUNNING):
            self.status, self.error = status, error

    def payload(self):
        return asdict(self)


class TurnBudgetMiddleware(AgentMiddleware):
    """业务模型轮次限制；与循环检测独立，保留最后输出但阻止后续工具。"""

    def __init__(self, maximum):
        self.maximum = maximum

    def after_model(self, state, runtime):
        count = runtime.context.get("_child_turns", 0) + 1
        runtime.context["_child_turns"] = count
        message = state["messages"][-1]
        if (
            count < self.maximum
            or not isinstance(message, AIMessage)
            or not message.tool_calls
        ):
            return None
        runtime.context["stop_reason"] = "turn_capped"
        extra = dict(message.additional_kwargs)
        extra.pop("tool_calls", None)
        extra.pop("function_call", None)
        content = message.content
        if isinstance(content, list):
            content = [
                b
                for b in content
                if not isinstance(b, dict) or b.get("type") not in _BLOCKS
            ]
        return {
            "messages": [
                message.model_copy(
                    update={
                        "content": content,
                        "tool_calls": [],
                        "invalid_tool_calls": [],
                        "additional_kwargs": extra,
                    }
                )
            ]
        }

    async def aafter_model(self, state, runtime):
        return self.after_model(state, runtime)


class SubagentExecutor:
    def __init__(self, *, config, role, tools, catalog, model_factory):
        self.config, self.role, self.catalog = config, role, catalog
        # 双保险：即使调用方误传父工具，子图也不能递归 task。
        self.tools = [tool for tool in tools if tool.name != "task"]
        self.model_factory = model_factory

    async def run(self, prompt, context, skill_context, result):
        """真正运行一次子 Agent；返回状态建议，最终终态由外层运行时确定。

        返回 completed 之前会先经过 finally。父工具收到完成通知时，子资源
        已收尾；不能在还有后台写文件时提前宣布“任务完成”。
        """
        from mini_deerflow.agents.lead_agent.agent import _build_middleware

        model = None
        collector = SubagentTokenCollector()
        try:
            # 在子循环创建模型，不把父循环已使用的异步 SDK 客户端跨循环复用。
            # 工厂只初始化本地对象；真正网络请求在下面 ainvoke 中 await。
            model = self.model_factory()
            middlewares = _build_middleware(
                model,
                config=self.config,
                workspace_root=self.config.sandbox_config().base_dir,
                skills_catalog=self.catalog,
            )
            middlewares.append(TurnBudgetMiddleware(self.config.subagents.max_turns))
            agent = create_agent(
                model=model,
                tools=self.tools,
                system_prompt=self.role.system_prompt + self.catalog.prompt(),
                middleware=middlewares,
                state_schema=ThreadState,
                checkpointer=False,
            )
            # recursion_limit 仅为独立的图安全阀，不作为业务 max_turns 的同义词。
            state = {}
            # state 保存最后一帧，用于提取最终答案；进度采集则在每帧进行。
            # 只等最终状态会让用户在长任务期间看不到任何中间步骤。
            # values 每帧可包含完整消息历史，一次工具节点也可新增多个结果。
            # 不能只取 messages[-1]，否则并行工具除最后一个以外都会丢失。
            async for frame in agent.astream(
                {
                    "messages": [HumanMessage(content=prompt)],
                    "skill_context": skill_context,
                },
                {"recursion_limit": 10000, "callbacks": [collector]},
                context=context,
                stream_mode="values",
            ):
                if not isinstance(frame, dict):
                    continue
                state = frame
                # 原始 values 会重复历史，去重交给 StepCollector。collector.total
                # 是此刻真实回调的累计快照，与消息显示的长短没有关系。
                result.capture_progress(
                    frame.get("messages", []),
                    collector.total(),
                    self.config.subagents.step_max_chars,
                )
            final = next(
                (
                    m
                    for m in reversed(state.get("messages", []))
                    if isinstance(m, AIMessage)
                ),
                None,
            )
            if final is not None:
                result.result = final.content
            if final is not None and final.additional_kwargs.get(
                "deerflow_error_fallback"
            ):
                return SubagentStatus.FAILED, "子模型调用失败，返回了兜底消息"
            elif final is None or not final.content:
                return SubagentStatus.FAILED, "子任务没有产生可用最终输出"
            else:
                return SubagentStatus.COMPLETED, None
        except GraphRecursionError:
            result.stop_reason = "graph_capped"
            return SubagentStatus.FAILED, "子图执行达到安全阀"
        finally:
            # 错误/取消可能没有正常最终响应，但它们不等于没执行过工具或没消费。
            # 因此清理和最终消费快照都放在 finally，不仅放在成功分支。
            # 图失败/取消不会保证 after_agent 执行，必须在外层幂等释放子租约。
            # 子 context 独立，不能释放父 Run 的租约。
            result.stop_reason = context.get("stop_reason", result.stop_reason)
            try:
                await await_drained(self._cleanup(context, model))
            finally:
                # 以模型回调快照为消费事实，不与图预算数字相加。回调可能
                # 先于 after_model 到达，失败/取消仍要发布已报告记录。
                result.publish_usage(collector.snapshot(), collector.total())

    @staticmethod
    async def _cleanup(context, model):
        try:
            release_runtime_sandbox(context)
        finally:
            # LangChain OpenAI 客户端的连接池属于本次子执行。先等关闭，再宣布
            # 执行已结束；其他模型适配器若无这些公共客户端字段则无需此清理。
            if model is not None:
                try:
                    client = getattr(model, "root_async_client", None)
                    if client is not None:
                        await client.close()
                finally:
                    client = getattr(model, "root_client", None)
                    if client is not None:
                        # 同步连接池关闭可能阻塞；线程操作完成后才结束清理。
                        await asyncio.to_thread(client.close)
