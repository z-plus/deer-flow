from langchain.agents.middleware import ModelCallLimitMiddleware, ToolRetryMiddleware

from mini_deerflow.middleware.llm_error_handling import LLMErrorHandlingMiddleware
from mini_deerflow.middleware.loop_detection import LoopDetectionMiddleware
from mini_deerflow.middleware.summarization import SummarizationMiddleware
from mini_deerflow.middleware.token_budget import TokenBudgetMiddleware
from mini_deerflow.middleware.tool_error_handling import ToolErrorHandlingMiddleware


def create_guard_middlewares(*,
                             warn_threshold=3,
                             hard_limit=5,
                             window_size=20,
                             summary_model=None,
                             summary_trigger_tokens=1200):
    """先处理工具异常，再检测重复调用；每个 Agent 独立创建实例。"""

    middlewares = [
        LLMErrorHandlingMiddleware(),
        ToolErrorHandlingMiddleware(),
        TokenBudgetMiddleware(),
        LoopDetectionMiddleware(
            warn_threshold=warn_threshold,
            hard_limit=hard_limit,
            window_size=window_size,
        ),
    ]
    if summary_model is not None:
        middlewares.append(SummarizationMiddleware(summary_model, trigger_tokens=summary_trigger_tokens))
    return middlewares
