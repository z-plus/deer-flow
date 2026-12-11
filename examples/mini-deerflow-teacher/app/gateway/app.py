"""Mini DeerFlow Gateway 的启动、生命周期与路由组装。"""

from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.routers import runs
from app.gateway.agent_runtime import ReloadingAgentRuntime
from mini_deerflow.agents import make_lead_agent
from mini_deerflow.checkpoints import create_memory_checkpointer
from mini_deerflow.models import create_chat_model
from mini_deerflow.runtime import RunManager
from mini_deerflow.streaming import MemoryStreamBridge
from mini_deerflow.tools import add
from mini_deerflow.tools.filesystem import create_filesystem_tools
from mini_deerflow.config import load_config
from mini_deerflow.sandbox.sandbox_provider import (
    get_sandbox_provider,
    shutdown_sandbox_provider,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """按照 DeerFlow 的方式初始化并清理 Gateway 运行时。

    所有需要跨请求共享的对象都在启动时创建一次，并保存到 app.state。
    路由通过 Request 获取这些对象，而不是自行创建或持有全局副本。
    """

    # 1. checkpoint 在整个 Gateway 生命周期内共享，保证同一 thread 的
    # 多次 Run 能恢复之前的消息状态。
    app.state.checkpointer = create_memory_checkpointer()
    # 策略只在服务启动时读取；模型参数和 HTTP 请求无权更换 Provider。
    # 未实现的 remote 会在这里明确失败，不会自动改为宿主机执行。
    # 统一在启动边界读 YAML、校验，再把同一个快照注入各服务。
    # 中间件在下一次 Run 开始时选取新快照；基础设施保持启动配置。
    app.state.config = load_config()
    sandbox_config = app.state.config.sandbox_config()
    app.state.sandbox_provider = get_sandbox_provider(sandbox_config)

    # Provider 已初始化，随后任何启动错误也必须清理，不能只包住 yield。
    app.state.run_manager = None
    app.state.stream_bridge = None
    try:
        # 模型、checkpointer、Provider 只在应用生命周期内构建并共享。
        app.state.model = create_chat_model(
            **app.state.config.model.model_dump(),
        )
        tools = [add, *create_filesystem_tools()]
        agent = make_lead_agent(
            model=app.state.model,
            tools=tools,
            checkpointer=app.state.checkpointer,
            config=app.state.config,
            workspace_root=sandbox_config.base_dir,
        )
        app.state.agent = ReloadingAgentRuntime(
            config=app.state.config,
            model=app.state.model,
            tools=tools,
            checkpointer=app.state.checkpointer,
            agent=agent,
        )
        app.state.stream_bridge = MemoryStreamBridge()
        app.state.run_manager = RunManager(app.state.agent, app.state.stream_bridge)
        yield
    finally:
        # 先停止执行，后关 Provider。即使前一步清理失败，也尝试关闭事件桥。
        try:
            if app.state.run_manager is not None:
                await app.state.run_manager.aclose()
        finally:
            try:
                shutdown_sandbox_provider()
            finally:
                if app.state.stream_bridge is not None:
                    await app.state.stream_bridge.close()


def create_app() -> FastAPI:
    """创建并配置 FastAPI Gateway；运行时对象由 lifespan 初始化。"""

    app = FastAPI(title="Mini DeerFlow Teacher", lifespan=lifespan)
    # 与 DeerFlow 一致：直接挂载各路由模块公开的 router 对象。
    app.include_router(runs.router)
    return app


# Uvicorn 使用的模块级 ASGI 应用，例如：uvicorn app.gateway.app:app
app = create_app()
