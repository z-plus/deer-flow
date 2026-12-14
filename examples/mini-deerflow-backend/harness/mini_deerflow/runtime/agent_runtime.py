"""每次 Run 选择配置快照；执行中不替换已经选定的 Agent。"""

import asyncio
import logging
from threading import RLock

from mini_deerflow.config import load_config
from mini_deerflow.agents import make_lead_agent

logger = logging.getLogger(__name__)


class ReloadingAgentRuntime:
    def __init__(
        self,
        *,
        config,
        model,
        tools,
        checkpointer,
        agent,
        skills_catalog=None,
        memory_manager=None,
    ):
        self._startup = config.model_copy(deep=True)
        self._config = config.model_copy(deep=True)
        self._model = model
        self._tools = tools
        self._checkpointer = checkpointer
        self._agent = agent
        self._lock = RLock()
        self._warned_restart = None
        self._skills_catalog = skills_catalog
        self._memory_manager = memory_manager

    def _select_agent(self):
        # 同一把锁按顺序读缓存并构造图，避免并发重载时回写较旧版本。
        # 此处不执行 Agent、不获取 Run 的 Sandbox 引用，也不启动子进程。
        with self._lock:
            config = load_config()
            restart = (
                config.memory.model_dump(),
                config.auth.model_dump(),
                # MCP 工具闭包与会话由 lifespan 创建，不能只重读 YAML 就在线
                # 换服务器；比较配置用于提示重启，并非执行热切换。
                config.mcp.model_dump(),
                config.subagents.model_dump(),
                config.skills.model_dump(),
                config.database.model_dump(),
                config.sandbox.model_dump(),
                config.model.model_dump(),
            )
            expected = (
                self._startup.memory.model_dump(),
                self._startup.auth.model_dump(),
                # 和启动时真正创建资源使用的配置比较，而不是与上一个 Run 比较。
                self._startup.mcp.model_dump(),
                self._startup.subagents.model_dump(),
                self._startup.skills.model_dump(),
                self._startup.database.model_dump(),
                self._startup.sandbox.model_dump(),
                self._startup.model.model_dump(),
            )
            if restart != expected and restart != self._warned_restart:
                logger.warning(
                    "database/model/sandbox/skills/subagents/mcp/auth/memory 配置已修改，重启后生效；本次只更新中间件参数"
                )
            self._warned_restart = restart if restart != expected else None
            # Provider、目录和模型客户端都在 lifespan 创建。
            # 继续使用启动快照，不能让新的目录配置与旧 Provider 混用。
            config = config.model_copy(
                update={
                    "memory": self._startup.memory,
                    "auth": self._startup.auth,
                    # 即便其他中间件参数变化触发重建图，MCP 仍沿用启动快照。
                    # 否则图中的旧工具可能与新配置服务器信息错配。
                    "mcp": self._startup.mcp,
                    "subagents": self._startup.subagents,
                    "skills": self._startup.skills,
                    "database": self._startup.database,
                    "sandbox": self._startup.sandbox,
                    "model": self._startup.model,
                },
                deep=True,
            )
            if config != self._config:
                agent = make_lead_agent(
                    model=self._model,
                    tools=self._tools,
                    checkpointer=self._checkpointer,
                    config=config,
                    workspace_root=config.sandbox_config().base_dir,
                    skills_catalog=self._skills_catalog,
                    memory_manager=self._memory_manager,
                )
                # 构造成功才提交；其他已开始的 Run 持有旧图，不受替换影响。
                self._agent, self._config = agent, config
            return self._agent

    async def _agent_for_run(self):
        # stat、读 YAML 和构造图是同步操作，放入线程，避免阻塞事件循环。
        # to_thread 取消等待不会强杀线程：构造图还会校验 Provider，因此
        # 必须保留 Task 引用，并在取消后等准备阶段结束，避免服务已关闭
        # Provider 后后台构造又触发初始化。shield 只保护子任务，不吞取消。
        task = asyncio.create_task(asyncio.to_thread(self._select_agent))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # 顺序：Run 收到取消 → 子线程继续准备 → 排空准备任务 → 重新
            # 抛出原取消；即使清理中再次 cancel，也不能提前遗留后台任务。
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not task.cancelled():
                task.exception()  # 取走准备异常；本次仍以外层取消作为终态。
            raise

    async def astream(self, *args, **kwargs):
        agent = await self._agent_for_run()
        async for event in agent.astream(*args, **kwargs):
            yield event

    async def ainvoke(self, *args, **kwargs):
        # 与 astream 使用相同的选图边界，保证非流式调用也能看到新参数。
        agent = await self._agent_for_run()
        return await agent.ainvoke(*args, **kwargs)
