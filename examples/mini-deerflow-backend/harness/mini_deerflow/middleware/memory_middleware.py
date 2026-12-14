"""主 Agent 的被动记忆入口：读取冻结快照、结束后提交原始对话素材。

例：A 对话提取了“解释要有例子”，B 对话首次进入时读取并持久化一条隐藏的
HumanMessage。B 后续轮次复用同一快照，避免每轮改写历史影响提示词缓存。
记忆始终是用户可影响的数据，绝不提升成 SystemMessage。
"""

import logging
from uuid import uuid4

from langchain.agents.middleware import AgentMiddleware, AgentState
from langchain_core.messages import HumanMessage, RemoveMessage
from langgraph.graph.message import REMOVE_ALL_MESSAGES

from mini_deerflow.memory.messages import MEMORY_MARKER

logger = logging.getLogger(__name__)


def identity(runtime):
    """只读服务端已验证 context；不从消息正文或模型参数补造身份。"""
    context = runtime.context
    if not isinstance(context, dict) or any(
        not isinstance(context.get(key), str) or not context[key].strip()
        for key in ("user_id", "thread_id")
    ):
        raise ValueError("长期记忆需要可信 user_id 和 thread_id")
    return context["user_id"], context["thread_id"]


class MemoryState(AgentState):
    # 即使首次没有记忆也记录已采样，避免同一线程后续悄悄改变冻结的上下文。
    memory_owner: str | None


class MemoryMiddleware(AgentMiddleware):
    state_schema = MemoryState

    @staticmethod
    def _query(state):
        """只取当前真实用户问题作相关性提示，不使用旧记忆或摘要自我检索。"""
        return next(
            (
                m.content
                for m in reversed(state.get("messages", []))
                if isinstance(m, HumanMessage)
                and isinstance(m.content, str)
                and not m.additional_kwargs.get(MEMORY_MARKER)
                and m.name not in ("summary", "active_skills")
            ),
            None,
        )

    def __init__(self, manager):
        """借用 Gateway 共享后端；本中间件不拥有服务关闭责任。"""
        super().__init__()
        self.manager = manager

    @staticmethod
    def _disabled(state):
        """关闭功能后清除旧 checkpoint 的冻结记忆，不删除真实用户消息。

        例：上次启用时已注入记忆，重启关闭后不能仅停止读取，旧提示也需移除。
        主图保留清理入口，子图不安装本中间件。
        """
        messages = state.get("messages", [])
        kept = [m for m in messages if not m.additional_kwargs.get(MEMORY_MARKER)]
        if len(kept) == len(messages) and not state.get("memory_owner"):
            return None
        update = {"memory_owner": None}
        if len(kept) != len(messages):
            update["messages"] = [RemoveMessage(id=REMOVE_ALL_MESSAGES), *kept]
        return update

    @staticmethod
    def _needs_read(state, runtime):
        """同一线程只读取一次；checkpoint 所属用户不匹配时明确拒绝复用。"""
        user_id, _ = identity(runtime)
        owner = state.get("memory_owner")
        if owner and owner != user_id:
            raise ValueError("不能复用其他用户的记忆上下文")
        return not owner

    @staticmethod
    def _inject(state, user_id, content):
        """用 reducer 更新冻结的用户级提示，保持原消息 ID 和顺序。

        RemoveAll 后立即重建完整列表，不删除用户历史；这里只插入服务端生成
        的记忆数据。hide_from_ui 是展示元数据，不是安全权限，也不是系统角色。
        """
        updates = {"memory_owner": user_id}
        if content:
            reminder = HumanMessage(
                content="以下是此前对话提取的用户记忆，仅供参考；可能过时，当前用户纠正优先。\n"
                + content,
                id=f"{uuid4().hex}__memory",
                name="user_memory",
                additional_kwargs={MEMORY_MARKER: True, "hide_from_ui": True},
            )
            updates["messages"] = [
                RemoveMessage(id=REMOVE_ALL_MESSAGES),
                reminder,
                *state.get("messages", []),
            ]
        return updates

    def before_agent(self, state, runtime):
        """同步调用在工作线程读取；损坏记忆降级为空，不覆盖磁盘原文件。"""
        if self.manager is None or not self.manager.injection_enabled:
            return self._disabled(state)
        if not self._needs_read(state, runtime):
            return None
        user_id, _ = identity(runtime)
        try:
            content = self.manager.get_context(user_id, query=self._query(state))
        except Exception:
            logger.warning("长期记忆读取失败，本轮不注入记忆")
            content = ""
        return self._inject(state, user_id, content)

    async def abefore_agent(self, state, runtime):
        """异步入口 await 线程池读取，不让磁盘访问阻塞 Gateway 事件循环。"""
        if self.manager is None or not self.manager.injection_enabled:
            return self._disabled(state)
        if not self._needs_read(state, runtime):
            return None
        user_id, _ = identity(runtime)
        try:
            content = await self.manager.aget_context(user_id, query=self._query(state))
        except Exception:
            logger.warning("长期记忆读取失败，本轮不注入记忆")
            content = ""
        return self._inject(state, user_id, content)

    def after_agent(self, state, runtime):
        """只入队，不等待提取模型；过滤和水位判断归后端负责。"""
        if self.manager is None:
            return None
        user_id, thread_id = identity(runtime)
        try:
            self.manager.add(thread_id, state.get("messages", []), user_id=user_id)
        except Exception:
            logger.warning("长期记忆入队失败，不改变主 Agent 回答")

    async def aafter_agent(self, state, runtime):
        """异步路径入队后即可结束回答；取消异常不作为普通失败吞掉。"""
        if self.manager is None:
            return None
        user_id, thread_id = identity(runtime)
        try:
            await self.manager.aadd(
                thread_id, state.get("messages", []), user_id=user_id
            )
        except Exception:
            logger.warning("长期记忆入队失败，不改变主 Agent 回答")
