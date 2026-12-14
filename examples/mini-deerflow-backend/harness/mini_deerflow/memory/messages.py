"""只保留宿主提示过滤边界；真实消息过滤直接复用生产实现。

例：Human → AI(tool_calls) → Tool → 最终 AI，只留下用户和最终响应。
不再生成上一版的持久化指纹，生产更新器负责内容身份水位与有界 LRU。
"""

from .vendor.deermem.core.message_processing import filter_messages_for_memory

MEMORY_MARKER = "teacher_memory_context"


def capture(messages):
    """摘要钩子只用返回值判断有无用户与最终回答，不自行决定提取是否成功。"""
    filtered = filter_messages_for_memory(
        [
            m
            for m in messages
            if not m.additional_kwargs.get(MEMORY_MARKER)
            and m.name not in ("summary", "active_skills")
            and not m.additional_kwargs.get("deerflow_error_fallback")
        ]
    )
    roles = {m.type for m in filtered}
    return filtered if {"human", "ai"}.issubset(roles) else []
