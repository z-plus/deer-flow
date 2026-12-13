"""按真实模型回调收集子消费，参照生产 SubagentTokenCollector。

每次子执行创建一个实例，不跨 Run 共享。回调可能先于图 after_model
到达，因此即使后续工具失败、图取消或超时，仍保留已报告的消费。
"""

from threading import RLock
from collections.abc import Mapping

from langchain_core.callbacks import BaseCallbackHandler

from mini_deerflow.subagents.usage import FIELDS, normalize_usage


class SubagentTokenCollector(BaseCallbackHandler):
    def __init__(self):
        self._lock = RLock()
        self._records = {}

    def on_llm_end(self, response, *, run_id, **kwargs):
        source_id = str(run_id)
        # 与生产一样，采用这次 LLM 调用首个报告用量的候选，避免多候选重复计费。
        for generations in response.generations:
            for generation in generations:
                message = getattr(generation, "message", None)
                raw = getattr(message, "usage_metadata", None) or {}
                if not isinstance(raw, Mapping) or any(
                    isinstance(raw.get(k, 0), bool)
                    or not isinstance(raw.get(k, 0), int)
                    or raw.get(k, 0) < 0
                    for k in ("input_tokens", "output_tokens")
                ):
                    continue
                usage = normalize_usage(
                    {
                        "input_tokens": raw.get("input_tokens", 0),
                        "output_tokens": raw.get("output_tokens", 0),
                        "total_tokens": raw.get(
                            "total_tokens",
                            raw.get("input_tokens", 0) + raw.get("output_tokens", 0),
                        ),
                    }
                )
                if usage is None or not any(usage.values()):
                    continue
                model = (getattr(message, "response_metadata", None) or {}).get(
                    "model_name"
                )
                with self._lock:
                    self._records.setdefault(
                        source_id,
                        {"source_run_id": source_id, "model_name": model, **usage},
                    )
                return

    def snapshot(self):
        # 回调可在线程池执行，取快照时同步；不把可变内部字典直接交给父执行。
        with self._lock:
            return [dict(record) for record in self._records.values()]

    def total(self):
        records = self.snapshot()
        # {} 表示没有报告，不把“未知”伪装成已确认零消费。
        return {key: sum(r[key] for r in records) for key in FIELDS} if records else {}
