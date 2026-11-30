"""按照 DeerFlow 的挂钩顺序组装本课中间件。"""

from .loop_detection import LoopDetectionMiddleware
from .tool_error_handling import ToolErrorHandlingMiddleware


def create_guard_middlewares(*, warn_threshold=3, hard_limit=5, window_size=20):
    """先处理工具异常，再检测重复调用；每个 Agent 独立创建实例。"""

    return [
        ToolErrorHandlingMiddleware(),
        LoopDetectionMiddleware(
            warn_threshold=warn_threshold,
            hard_limit=hard_limit,
            window_size=window_size,
        ),
    ]
