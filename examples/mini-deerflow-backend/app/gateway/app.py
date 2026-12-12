"""Mini DeerFlow Gateway 的启动、生命周期与路由组装。"""

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.routers import runs, threads
from mini_deerflow.skills.catalog import SkillCatalog
from mini_deerflow.streaming.database import DatabaseStreamBridge
from mini_deerflow.agents import make_lead_agent
from mini_deerflow.models import create_chat_model
from mini_deerflow.persistence.provider import open_storage, drain_close
from mini_deerflow.runtime import RunManager
from mini_deerflow.config import load_config
from mini_deerflow.runtime.agent_runtime import ReloadingAgentRuntime
from mini_deerflow.sandbox.sandbox_provider import (
    get_sandbox_provider,
    shutdown_sandbox_provider,
)
from mini_deerflow.streaming import MemoryStreamBridge
from mini_deerflow.subagents.runtime import SubagentRuntime
from mini_deerflow.subagents.task_tool import create_task_tool
from mini_deerflow.tools import add, multiply, division
from dotenv import load_dotenv

from mini_deerflow.tools.filesystem import create_filesystem_tools

load_dotenv(override=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """按照 DeerFlow 的方式初始化并清理 Gateway 运行时。

    所有需要跨请求共享的对象都在启动时创建一次，并保存到 app.state。
    路由通过 Request 获取这些对象，而不是自行创建或持有全局副本。
    """
    load_dotenv(override=True)
    # 统一数据库配置在启动时读取。底层连接在整个 Gateway 生命周期共享，
    # 运行中的 Run 不会因为 YAML 热更新突然切换数据库。
    app.state.config = load_config()
    async with open_storage(app.state.config.database) as storage:
        app.state.checkpointer = storage.checkpointer
        app.state.run_store = storage.run_store
        app.state.conversation_store = storage.conversations
        app.state.run_manager = None
        app.state.stream_bridge = None
        app.state.sandbox_provider = None
        app.state.subagent_runtime = None
        try:
            sandbox_config = app.state.config.sandbox_config()
            app.state.sandbox_provider = get_sandbox_provider(sandbox_config)
            credentials = {
                "api_key": os.getenv("API_KEY"),
                "base_url": os.getenv("BASE_URL"),
            }
            app.state.model = create_chat_model(
                **app.state.config.model.model_dump(), app_config=credentials
            )
            tools = [add, multiply, division, *create_filesystem_tools()]

            # 获取技能信息
            # 元数据只在启动扫描；服务对象经 Middleware 注入每 Run 的 context。
            app.state.skills_catalog = SkillCatalog(
                app.state.config.skills.root, app.state.config.skills.enabled
            )

            # 是否开启子agent
            if app.state.config.subagents.enabled:
                app.state.subagent_runtime = SubagentRuntime(
                    app.state.config.subagents.max_concurrent
                )
                # 先启动隔离循环再注册工具；启动失败不能暴露半可用服务。
                await app.state.subagent_runtime.start()
                child_tools = list(tools)
                tools.append(
                    create_task_tool(
                        service=app.state.subagent_runtime,
                        config=app.state.config,
                        tools=child_tools,
                        catalog=app.state.skills_catalog,
                        model_factory=lambda: create_chat_model(
                            **app.state.config.model.model_dump(),
                            app_config=credentials,
                        ),
                    )
                )

            agent = make_lead_agent(
                model=app.state.model,
                tools=tools,
                checkpointer=app.state.checkpointer,
                config=app.state.config,
                workspace_root=sandbox_config.base_dir,
                skills_catalog=app.state.skills_catalog,
            )
            app.state.agent = ReloadingAgentRuntime(
                config=app.state.config,
                model=app.state.model,
                tools=tools,
                checkpointer=app.state.checkpointer,
                agent=agent,
                skills_catalog=app.state.skills_catalog,
            )
            app.state.stream_bridge = (
                DatabaseStreamBridge(storage.conversations)
                if storage.conversations is not None
                else MemoryStreamBridge()
            )
            app.state.run_manager = RunManager(
                app.state.agent,
                app.state.stream_bridge,
                store=app.state.run_store,
            )
            yield
        finally:
            # 必须先等待所有 Run 收尾，让最终状态与 checkpoint 写入完成。
            # 之后才退出外层 open_storage，关闭 saver 连接/池与 ORM 引擎。
            try:
                if app.state.run_manager is not None:
                    await drain_close(app.state.run_manager.aclose())
            finally:
                try:
                    try:
                        # 主 Run 排空后，再兜底停止子执行；所有子租约释放后
                        # 才能关闭 Provider，避免子线程仍持有已关闭的资源。
                        if app.state.subagent_runtime is not None:
                            await app.state.subagent_runtime.stop()
                    finally:
                        if app.state.sandbox_provider is not None:
                            shutdown_sandbox_provider()
                finally:
                    if app.state.stream_bridge is not None:
                        await app.state.stream_bridge.close()


def create_app() -> FastAPI:
    """创建并配置 FastAPI Gateway；运行时对象由 lifespan 初始化。"""

    app = FastAPI(title="Mini DeerFlow Backend", lifespan=lifespan)
    # 与 DeerFlow 一致：直接挂载各路由模块公开的 router 对象。
    app.include_router(runs.router)
    app.include_router(threads.router)
    return app


# Uvicorn 使用的模块级 ASGI 应用，例如：uvicorn app.gateway.app:app
app = create_app()
