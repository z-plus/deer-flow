from typing import Sequence, TypedDict

from langchain.agents import create_agent
from langchain_core.language_models import BaseChatModel
from langchain_core.tools import BaseTool
from langgraph.checkpoint.base import BaseCheckpointSaver

from mini_deerflow.agents.thread_state import ThreadState
from mini_deerflow.middleware import create_guard_middlewares


SYSTEM_PROMPT = "你是一个人工智能助手，帮助用户准确地完成任务。"


class RequestContext(TypedDict):
    """一次 Agent 请求携带的业务上下文。"""

    thread_id: str
    user_id: str


def make_lead_agent(
    *,
    model: BaseChatModel,
    tools: Sequence[BaseTool],
    checkpointer: BaseCheckpointSaver | None = None,
    loop_warn_threshold: int = 3,
    loop_hard_limit: int = 5,
    summary_trigger_tokens: int = 12000,
):
    """使用 LangChain ``create_agent`` 创建主 Agent。"""

    return create_agent(
        model=model,
        tools=list(tools),
        system_prompt=SYSTEM_PROMPT,
        state_schema=ThreadState,
        context_schema=RequestContext,
        checkpointer=checkpointer,
        # 运行保护由中间件提供，继续使用 create_agent() 管理 Agent 循环。
        middleware=create_guard_middlewares(
            warn_threshold=loop_warn_threshold,
            hard_limit=loop_hard_limit,
            # 复用已注入模型生成摘要，内部绑定 nostream 副本隔离摘要输出。
            summary_model=model,
            summary_trigger_tokens=summary_trigger_tokens,
        ),
    )


def build_agent_graph(
    *,
    model: BaseChatModel,
    tools: Sequence[BaseTool],
    checkpointer: BaseCheckpointSaver | None = None,
):
    """兼容早期教学代码；新代码应使用 ``make_lead_agent``。"""

    return make_lead_agent(
        model=model,
        tools=tools,
        checkpointer=checkpointer,
    )
