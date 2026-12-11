"""按照 DeerFlow 的挂钩顺序组装本课中间件。"""

from .loop_detection import LoopDetectionMiddleware
from .llm_error_handling import LLMErrorHandlingMiddleware
from .tool_error_handling import ToolErrorHandlingMiddleware
from .token_budget import TokenBudgetMiddleware
from .summarization import SummarizationMiddleware


def create_guard_middlewares(*, warn_threshold=3, hard_limit=5, window_size=20, summary_model=None, summary_trigger_tokens=12000):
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
