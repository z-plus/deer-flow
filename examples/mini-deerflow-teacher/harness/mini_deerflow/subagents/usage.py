"""子用量契约与 Run 级收尾账本；正文里的数字不是可信用量。

生产对应 status_contract.py 和 Journal 的外部消费入口。本课没有完整
Journal，以父 runtime.context 中的终态收据兜底取消/失败，不建立全局缓存。
"""

from collections.abc import Mapping
from threading import RLock

USAGE_KEY = "subagent_token_usage"
ATTRIBUTED_KEY = "subagent_token_usage_attributed"
EXECUTION_KEY = "subagent_execution_id"
SOURCES_KEY = "subagent_usage_sources"
RECEIPTS_KEY = "_subagent_usage_receipts"
FIELDS = ("input_tokens", "output_tokens", "total_tokens")


def normalize_usage(value):
    """与生产契约一致：三项非负整数，bool 不算合法整数；非法返回 None。"""
    if not isinstance(value, Mapping):
        return None
    if any(
        isinstance(value.get(k), bool)
        or not isinstance(value.get(k), int)
        or value[k] < 0
        for k in FIELDS
    ):
        return None
    return {k: value[k] for k in FIELDS}


def record_receipt(context, result):
    """终态已清理后存一次快照；执行 UUID 去重，不依赖可能重复的 tool_call_id。"""
    usage = normalize_usage(result.token_usage)
    if usage is None:
        return
    lock = context.setdefault("_subagent_usage_lock", RLock())
    with lock:
        context.setdefault(RECEIPTS_KEY, {})[result.task_id] = usage


def finalize_usage(context):
    """补入尚未通过消息预算计数的终态消费，仅用于主 Run 最终收尾。

    正常回填已被预算扫描的收据不能再加一次。取消可能没有 ToolMessage，
    此时补齐收据；这是已发生消费的统计，不是取消后重新执行预算控制。
    """
    scope = context.get("_token_budget")
    receipts = context.get(RECEIPTS_KEY, {})
    if scope is None and not receipts:
        return context.get("token_usage")
    if scope is None:
        scope = context.setdefault(
            "_token_budget",
            {"seen": {}, "input": 0, "output": 0, "warned": False, "pending": False},
        )
    counted = scope.setdefault("child_counted", set())
    with context.setdefault("_subagent_usage_lock", RLock()):
        for execution_id, usage in receipts.items():
            if execution_id not in counted:
                scope["input"] += usage["input_tokens"]
                scope["output"] += usage["output_tokens"]
                counted.add(execution_id)
    context["token_usage"] = {
        "input_tokens": scope["input"],
        "output_tokens": scope["output"],
        "total_tokens": scope["input"] + scope["output"],
    }
    return context["token_usage"]
