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
    # 每个 Run 启动时由 ThreadDataMiddleware 重算；不能当身份认证依据。
    thread_data: dict[str, str]
    # 仅保存可恢复的标识，实例归属仍由当前 Provider 与运行身份核对。
    sandbox: dict[str, str]
    # 覆盖型技能引用；正文不重复塞入此字段，摘要删除消息后引用仍保留。
    # 权限始终查当前可信目录，不能把 checkpoint 中的描述当作权限声明。
    skill_context: list[dict[str, str]]
