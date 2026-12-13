"""子终态用量回填：参照生产 CompletedSubagentUsageMiddleware。

只在 after_model 处理紧邻当前响应之前的一批工具结果，查找最近的匹配
委派消息；不按全局 tool_call_id 缓存。没有历史扫描，避免跨 Run 重算。
"""

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, ToolMessage

from mini_deerflow.subagents.usage import (
    ATTRIBUTED_KEY,
    EXECUTION_KEY,
    FIELDS,
    SOURCES_KEY,
    USAGE_KEY,
    normalize_usage,
)


def attribute_completed_usage(messages):
    updates = {}
    if not messages or not isinstance(messages[-1], AIMessage):
        return []
    index = len(messages) - 2
    while index >= 0 and isinstance(messages[index], ToolMessage):
        tool = messages[index]
        metadata = tool.additional_kwargs
        usage = normalize_usage(metadata.get(USAGE_KEY))
        execution_id = metadata.get(EXECUTION_KEY)
        if (
            tool.name == "task"
            and usage is not None
            and isinstance(execution_id, str)
            and execution_id
            and metadata.get(ATTRIBUTED_KEY) is not True
        ):
            # 找到该次subagent调用的那条aimessage信息，将token消耗的信息合并到aimessage中，让token_budge能够进行统计
            for parent_index in range(index - 1, -1, -1):
                parent = messages[parent_index]
                # 判断是否是发起subgent的 AIMessage
                if not isinstance(parent, AIMessage) or not any(
                    c.get("name") == "task" and c.get("id") == tool.tool_call_id
                    for c in parent.tool_calls
                ):
                    continue
                # 同一父响应可发多个 task，必须在已有副本上继续合并，不能
                # 每次都从原消息复制导致“最后一次回填覆盖其他子消费”。
                parent = updates.get(parent_index, parent)
                extra = dict(parent.additional_kwargs)
                sources = dict(extra.get(SOURCES_KEY, {}))
                if execution_id not in sources:
                    previous = parent.usage_metadata or {}
                    merged = {
                        **previous,
                        **{k: previous.get(k, 0) + usage[k] for k in FIELDS},
                    }
                    sources[execution_id] = usage
                    extra[SOURCES_KEY] = sources
                    updates[parent_index] = parent.model_copy(
                        update={"usage_metadata": merged, "additional_kwargs": extra}
                    )
                updates[index] = tool.model_copy(
                    update={"additional_kwargs": {**metadata, ATTRIBUTED_KEY: True}}
                )
                break
        index -= 1
    # 保持消息 ID；add_messages reducer 用副本替换原消息，不追加历史副本。
    return [updates[i] for i in sorted(updates)]


class CompletedSubagentUsageMiddleware(AgentMiddleware):
    def after_model(self, state, runtime):
        updates = attribute_completed_usage(state.get("messages", []))
        return {"messages": updates} if updates else None

    async def aafter_model(self, state, runtime):
        # 纯消息处理，无磁盘与网络操作；同步异步共享相同归因规则。
        return self.after_model(state, runtime)
