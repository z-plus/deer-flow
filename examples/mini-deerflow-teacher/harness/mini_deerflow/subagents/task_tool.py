"""主图的委派工具，也是本课事件观察与收尾的协调入口。

例：主模型发出 task(prompt="计算1+2", id="call-1")：
    submit 校验身份和权限 → Runtime 接收子执行 E。
    TaskProgress 发布 task_started（尚不代表已获得并发容量）。
    子循环执行模型/工具；父工具每隔 event_poll_interval 读取新步骤。
    子请求add、工具返回3、子回答，会依次成为 task_running。
    子执行清理完资源 → finish 补发余下步骤并发布 task_completed。
    返回 ToolMessage(tool_call_id="call-1") → 主模型继续汇总。

取消例：用户停止父 Run → 观察等待收到 CancelledError → finally 请求取消子任务
并等待清理 → 保存已报告消费 → 发布 task_cancelled → 继续传播父取消。
不能只停止轮询、把子执行留在后台；也不能为取消伪造成功 ToolMessage。

同步 task 与异步 atask 是一个模型工具的两种实现，不是两个模型可选工具。
本文件只传明确任务，不复制父消息、租约、预算或回调对象。
"""

from copy import deepcopy
import json
from threading import RLock
import asyncio
import logging
import sys
from concurrent.futures import TimeoutError as FutureTimeoutError

from langchain.tools import ToolRuntime
from langchain_core.messages import ToolMessage
from langchain_core.tools import StructuredTool

from mini_deerflow.skills.tool_policy import allowed_names
from mini_deerflow.subagents.config import get_subagent_config
from mini_deerflow.subagents.executor import SubagentExecutor, SubagentStatus
from mini_deerflow.subagents.events import TaskProgress
from mini_deerflow.runtime.cancellation import await_drained
from mini_deerflow.subagents.usage import (
    EXECUTION_KEY,
    USAGE_KEY,
    normalize_usage,
    record_receipt,
)


def create_task_tool(*, service, config, tools, catalog, model_factory):
    """捕获服务端依赖，返回 StructuredTool；创建工具时不启动子任务。

    service 是生命周期中已启动的 SubagentRuntime，model_factory 到子执行
    阶段才创建模型。runtime 参数由框架隐藏注入，模型只能填任务和角色名。
    """

    def submit(runtime, prompt, subagent_type):
        """准备与提交业务任务，和事件 emit 的职责分开。

        参数或权限校验失败时没有子执行，也不会发“已启动”事件。
        成功后返回 Execution，它有真实后台 Task、完成 Future 和结果对象。
        """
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
        """给主模型的最终工具结果；不是进度事件，也不是额外的一次计费。

        正文提供结构化结果，元数据保留第三课可信用量供归因；事件里的 usage
        只用于观察，不能再加一次。tool_call_id 必须匹配原父模型调用。
        """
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
        # TaskProgress 每次调用独立创建，不共享其他子任务的 cursor/sequence。
        progress = TaskProgress(
            runtime, execution, prompt, subagent_type, config.model.model
        )
        # 同步工具运行在调用线程；子任务在专属循环执行，不能在其自身线程调用。
        # Future.result 阻塞到清理完成，不能通过停止等待假装取消成功。
        try:
            progress.emit_sync("task_started", status="pending", usage={})
            while not execution.done.done():
                # 先发已采集步骤，再阻塞等待一小段时间。超时仅说明还没完成，
                # 不是子任务业务超时；真正的超时由 SubagentRuntime 处理。
                progress.flush_sync()
                try:
                    execution.done.result(timeout=config.subagents.event_poll_interval)
                except FutureTimeoutError:
                    continue
            return message(execution.done.result(), runtime)
        finally:
            original_error = sys.exc_info()[1]
            # 在 finally 中 sys.exc_info 可取得正在传播的原异常。若清理后的
            # 事件发布也失败，不能用这个次要错误覆盖原执行错误或取消。
            if not execution.done.done():
                service.cancel(execution)
                try:
                    execution.done.result()
                except Exception:
                    pass  # 原执行异常仍由上面的等待传播，不在清理中替换它。
            record_receipt(runtime.context, execution.result)
            try:
                progress.finish_sync()
            except Exception:
                if original_error is None:
                    raise
                logging.warning("子任务清理后的终态事件发布失败，保留原异常")

    async def atask(
        runtime: ToolRuntime[dict], prompt: str, subagent_type: str = "general-purpose"
    ) -> ToolMessage:
        """异步观察循环：不阻塞 Gateway，子步骤仍由另一个循环产生。

        asyncio.wait 的 timeout 只控制“多久检查一次进度”，不会取消 Future。
        完成 Future 与后台任务不同，不能 cancel 它来冒充子执行已经停止。
        """
        execution = submit(runtime, prompt, subagent_type)
        progress = TaskProgress(
            runtime, execution, prompt, subagent_type, config.model.model
        )
        future = None
        try:
            await progress.emit("task_started", status="pending", usage={})
            future = asyncio.wrap_future(execution.done)
            # concurrent Future 属于跨线程完成通知；wrap_future 桥接成父循环
            # 可等待对象。显式保存它，清理时也要读取其异常，避免无人消费。
            while not future.done():
                await progress.flush()
                # wait 超时不会取消 Future，也不会阻塞 Gateway 循环。
                # 子步骤由子循环写入，父工具只观察快照，不跨循环调用 writer。
                await asyncio.wait(
                    {future}, timeout=config.subagents.event_poll_interval
                )
            return message(await future, runtime)
        finally:
            # 观察循环收到父取消后进入这里，显式取消并排空真实子执行，
            # 再发终态；不为取消伪造 ToolMessage，仍保留消费供 Run 收尾。
            original_error = sys.exc_info()[1]

            async def finish():
                # 这是父工具拥有的收尾协程，不是新的业务子任务。
                # 正常返回时子任务已完成；发布失败/父取消时可能仍在运行。
                if not execution.done.done():
                    service.cancel(execution)
                try:
                    if future is None:
                        await service.wait(execution)
                    else:
                        # 消费原 Future 的异常，避免图控制信号成为未读取异常。
                        # 外层 await_drained 保护清理，因此不会将父取消转发给它。
                        await asyncio.shield(future)
                except Exception:
                    pass
                record_receipt(runtime.context, execution.result)
                # 在子清理结束后发布终态，父取消也要等终态持久化再继续传播。
                await progress.finish()

            try:
                # 外层反复取消也必须等 finish 真正完成。否则主 Run 已发 end，
                # 子步骤/终态还没落库，重连时就会看到不完整的执行历史。
                await await_drained(finish())
            except Exception:
                if original_error is None:
                    raise
                logging.warning("子任务清理后的终态事件发布失败，保留原异常")

    # 模型看到一个名为 task 的工具；框架同步执行用 task，异步执行用 atask。
    return StructuredTool.from_function(task, coroutine=atask)
