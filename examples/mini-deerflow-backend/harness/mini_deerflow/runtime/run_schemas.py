"""Run 的数据契约，独立于调度器与存储，避免三者互相导入。

沿用阶段 4～7 的公开字段与状态名称；生产对应 runtime/runs/schemas.py。
这里描述一次执行，不保存 asyncio.Task、Agent 或 Sandbox 实例。
"""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class RunNotFoundError(RuntimeError):
    """业务层查询不到 Run；HTTP 路由负责将其转换为 404。"""


@dataclass
class RunSnapshot:
    """Run 元数据快照；目前字段无嵌套可变对象，可用 replace 复制。"""

    run_id: str
    thread_id: str
    user_id: str
    status: RunStatus
    created_at: datetime
    updated_at: datetime
    error: str | None = None
