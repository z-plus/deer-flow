from typing import Annotated, TypedDict
import operator
from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages
from langchain.agents import AgentState

class ThreadState(AgentState):
    """Agent thread 的状态结构。

    ``messages`` 及其 reducer 直接继承自 LangChain 的 ``AgentState``；
    ``model_calls`` 演示如何增加一个使用加法 reducer 的自定义字段。
    """

    model_calls: Annotated[int, operator.add]
    # 覆盖型字段：每次新摘要合并旧摘要后整体替换，随消息一起保存到 checkpoint。
    summary_text: str
