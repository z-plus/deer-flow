from mini_deerflow.config import load_config

from mini_deerflow.middleware.llm_error_handling import LLMErrorHandlingMiddleware
from mini_deerflow.middleware.loop_detection import LoopDetectionMiddleware
from mini_deerflow.middleware.sandbox_audit import SandboxAuditMiddleware
from mini_deerflow.middleware.subagent_usage import CompletedSubagentUsageMiddleware
from mini_deerflow.middleware.summarization import SummarizationMiddleware
from mini_deerflow.middleware.token_budget import TokenBudgetMiddleware
from mini_deerflow.middleware.tool_error_handling import ToolErrorHandlingMiddleware
from mini_deerflow.sandbox.workspace import ThreadDataMiddleware
from mini_deerflow.middleware.sandbox_middleware import SandboxMiddleware


def create_guard_middlewares(
    *,
    config=None,
    warn_threshold=None,
    hard_limit=None,
    window_size=None,
    summary_model=None,
    summary_trigger_tokens=None,
    workspace_root=None,
    skills_catalog=None,
    tool_approval=False,
    memory_manager=None,
    memory_policy=False,
):
    """先处理工具异常，再检测重复调用；每个 Agent 独立创建实例。"""

    # Gateway 传入启动时已校验的同一份配置；独立脚本才在这里读取。
    # 保留显式 Python 参数用于测试/嵌入调用，不再使用环境变量作为配置源。
    config = config if config is not None else load_config()
    loop = config.loop_detection.model_dump()
    for key, value in (
        ("warn_threshold", warn_threshold),
        ("hard_limit", hard_limit),
        ("window_size", window_size),
    ):
        if value is not None:
            loop[key] = value
    summary = config.summarization.model_dump()
    if summary_trigger_tokens is not None:
        summary["trigger_tokens"] = summary_trigger_tokens
    middlewares = [
        LLMErrorHandlingMiddleware(**config.llm_error_handling.model_dump()),
        # 审计在异常转换外侧：先拦高风险；中风险执行后仍能给错误结果加警告。
        SandboxAuditMiddleware(),
        ToolErrorHandlingMiddleware(),
        TokenBudgetMiddleware(**config.token_budget.model_dump()),
        # after_model 按列表逆序执行：回填先执行，再由预算扫描消息差额。
        # 若移到 TokenBudget 前面，主预算会晚一轮才看到子消费。
        CompletedSubagentUsageMiddleware(),
        LoopDetectionMiddleware(**loop),
    ]
    # 阶段 7 增量，根目录由 Gateway 注入，不配置时沿用阶段 6 行为。
    if workspace_root is not None:
        middlewares.insert(0, ThreadDataMiddleware(workspace_root))
        # 先准备 thread_data，再获取执行环境；实例对象不进入 checkpoint。
        middlewares.insert(1, SandboxMiddleware())
    if summary_model is not None:
        from mini_deerflow.memory.summarization_hook import MemoryFlushHook

        middlewares.append(
            SummarizationMiddleware(
                summary_model,
                memory_hook=MemoryFlushHook(memory_manager) if memory_manager else None,
                **summary,
            )
        )

    if memory_policy or memory_manager is not None:
        from mini_deerflow.middleware.memory_middleware import MemoryMiddleware

        # 主图关闭服务后仍需清理旧 checkpoint 的冻结记忆；子图默认不安装。
        middlewares.append(MemoryMiddleware(memory_manager))

    if skills_catalog is not None:
        from mini_deerflow.skills.catalog import SkillsMiddleware
        from mini_deerflow.skills.middleware import SkillToolPolicyMiddleware

        middlewares.append(SkillsMiddleware(skills_catalog))
        # before_model 必须先提取技能证据，再让摘要删除旧工具消息。
        middlewares.insert(0, SkillToolPolicyMiddleware(skills_catalog))

    if tool_approval:
        from mini_deerflow.middleware.tool_approval import MainToolApprovalMiddleware

        # 只在主图安装且位于工具包装链内侧；Skills/审计先判断，批准也不越权。
        middlewares.append(
            MainToolApprovalMiddleware(
                config.tool_approval.read_only_tools,
                config.tool_approval.timeout_seconds,
            )
        )
    return middlewares
