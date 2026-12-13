"""主图 task 工具；只传明确任务，不复制父消息、租约、预算或回调对象。

同步 invoke 和异步 Gateway 都等待同一隔离执行，结果始终与原调用 ID 配对。
"""

from copy import deepcopy
import json
from threading import RLock

from langchain.tools import ToolRuntime
from langchain_core.messages import ToolMessage
from langchain_core.tools import StructuredTool

from mini_deerflow.skills.tool_policy import allowed_names
from mini_deerflow.subagents.config import get_subagent_config
from mini_deerflow.subagents.executor import SubagentExecutor, SubagentStatus
from mini_deerflow.subagents.usage import (
    EXECUTION_KEY,
    USAGE_KEY,
    normalize_usage,
    record_receipt,
)


def create_task_tool(*, service, config, tools, catalog, model_factory):
    def submit(runtime, prompt, subagent_type):
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("子任务描述不能为空")
        role = get_subagent_config(subagent_type)
        context = runtime.context
        if not isinstance(context, dict):
            raise ValueError("task 需要可信运行 context")
        identity = {}
        for key in ("user_id", "thread_id"):
            value = context.get(key)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"task 缺少 {key}")
            identity[key] = value
        # 同一模型批次可能在线程中并行执行同步工具，计数需要 Run 级锁。
        # setdefault 不把锁放进 State；不同 Run 仍有独立计数。
        lock = context.setdefault("_subagent_count_lock", RLock())
        with lock:
            count = context.get("_subagent_count", 0)
            if count >= config.subagents.max_total_per_run:
                raise PermissionError(
                    "本次 Run 的子任务委派次数达到上限，请直接完成或汇总"
                )
            context["_subagent_count"] = count + 1
        entries = deepcopy(runtime.state.get("skill_context", []))
        # 父图已加载的技能策略不能通过 task 绕过；子图继承轻量引用，重新核对。
        by_path = {s.virtual_path: s for s in catalog.skills.values() if s.enabled}
        skills = []
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("path") not in by_path:
                raise PermissionError("父技能引用无法解析，拒绝委派")
            skills.append(by_path[entry["path"]])
        allowed = allowed_names(skills)
        child_tools = [
            t
            for t in tools
            if t.name != "task" and (allowed is None or t.name in allowed)
        ]
        executor = SubagentExecutor(
            config=config,
            role=role,
            tools=child_tools,
            catalog=catalog,
            model_factory=model_factory,
        )
        return service.submit(executor, prompt, identity, entries, runtime.tool_call_id)

    def message(result, runtime):
        payload = result.payload()
        metadata = {"subagent_result": payload, EXECUTION_KEY: result.task_id}
        usage = normalize_usage(result.token_usage)
        if usage is not None:
            metadata[USAGE_KEY] = usage
        return ToolMessage(
            content=json.dumps(payload, ensure_ascii=False),
            name="task",
            tool_call_id=runtime.tool_call_id,
            status="success" if result.status == SubagentStatus.COMPLETED else "error",
            additional_kwargs=metadata,
        )

    def task(
        runtime: ToolRuntime[dict], prompt: str, subagent_type: str = "general-purpose"
    ) -> ToolMessage:
        """委派一个边界明确的独立子任务并等待结果。仅在专长、上下文隔离或独立并行有实质收益时使用；不要委派需用户澄清的工作，不并行修改同一文件。子角色只支持 general-purpose。"""
        execution = submit(runtime, prompt, subagent_type)
        # 同步工具运行在调用线程；子任务在专属循环执行，不能在其自身线程调用。
        # Future.result 阻塞到清理完成，不能通过停止等待假装取消成功。
        try:
            return message(execution.done.result(), runtime)
        finally:
            record_receipt(runtime.context, execution.result)

    async def atask(
        runtime: ToolRuntime[dict], prompt: str, subagent_type: str = "general-purpose"
    ) -> ToolMessage:
        execution = submit(runtime, prompt, subagent_type)
        try:
            return message(await service.wait(execution), runtime)
        finally:
            # wait 收到父取消时先排空，再抛 CancelledError，所以这里能取得
            # 最终子快照；不为取消伪造 ToolMessage，仍保留消费供 Run 收尾。
            record_receipt(runtime.context, execution.result)

    return StructuredTool.from_function(task, coroutine=atask)
