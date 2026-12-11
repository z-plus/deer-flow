"""Mini DeerFlow Gateway 的启动、生命周期与路由组装。"""

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from langgraph.checkpoint.memory import InMemorySaver

from app.routers import runs
from mini_deerflow.agents import make_lead_agent
from mini_deerflow.models import create_chat_model
from mini_deerflow.runtime import RunManager
from mini_deerflow.config import load_config
from mini_deerflow.runtime.agent_runtime import ReloadingAgentRuntime
from mini_deerflow.sandbox.sandbox_provider import (
    get_sandbox_provider,
    shutdown_sandbox_provider,
)
from mini_deerflow.streaming import MemoryStreamBridge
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
    # 1. checkpoint 在整个gateway生命周期中共享，保证能够正确回复agent状态
    app.state.checkpointer = InMemorySaver()
    # 策略只在服务启动时读取；模型参数和 HTTP 请求无权更换 Provider。
    # 未实现的 remote 会在这里明确失败，不会自动改为宿主机执行。
    # 保存启动快照：中间件参数由运行适配器在每次 Run 开始前检查更新；
    # 模型客户端、Provider 和根目录仍属于需要重启的基础设施。
    app.state.config = load_config()
    sandbox_config = app.state.config.sandbox_config()
    app.state.sandbox_provider = get_sandbox_provider(sandbox_config)

    # Provider 已初始化，随后任何启动错误也必须清理，不能只包住 yield。
    app.state.run_manager = None
    app.state.stream_bridge = None

    try:
        # 2. 创建一个模型，后续不用再传递模型参数
        config = {
            "api_key": os.getenv("API_KEY"),
            "base_url": os.getenv("BASE_URL"),
        }
        # 模型名称/Provider 来自 YAML；凭据仍沿用当前 .env 接入方式。
        # 不把 API_KEY 或 BASE_URL 的实际值写入可提交配置模板。
        app.state.model = create_chat_model(
            **app.state.config.model.model_dump(), app_config=config
        )

        # 3. 沿用前面阶段的 lead agent，通过 LangChain create_agent() 创建，
        # 不在 Gateway 中重新实现 Agent 循环。
        tools = [add, multiply, division, *create_filesystem_tools()]
        agent = make_lead_agent(
            model=app.state.model,
            tools=tools,
            checkpointer=app.state.checkpointer,
            config=app.state.config,
            # 优先使用服务配置；未配置时放在当前运行用户的主目录下。
            # Windows 本机通常为 C:/Users/Lenovo/.mini-deerflow，与仓库位置无关。
            workspace_root=sandbox_config.base_dir,
        )
        # RunManager 持有适配器：每次调用先选择图，再执行真正的 Agent。
        # 正在执行的 Run 保持自己已经选中的图和中间件配置。
        app.state.agent = ReloadingAgentRuntime(
            config=app.state.config,
            model=app.state.model,
            tools=tools,
            checkpointer=app.state.checkpointer,
            agent=agent,
        )

        # 4. RunManager 持有同一个 lead agent，负责所有 HTTP Run 的异步执行。
        app.state.stream_bridge = MemoryStreamBridge()
        app.state.run_manager = RunManager(
            app.state.agent, bridge=app.state.stream_bridge
        )

        # yield 之后 FastAPI 开始接受请求，路由此时可以访问 app.state。
        yield
    finally:
        # 5. Gateway 关闭时先清理仍在执行的 Run，避免后台任务泄漏。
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

    app = FastAPI(title="Mini DeerFlow Backend", lifespan=lifespan)
    # 与 DeerFlow 一致：直接挂载各路由模块公开的 router 对象。
    app.include_router(runs.router)
    return app


# Uvicorn 使用的模块级 ASGI 应用，例如：uvicorn app.gateway.app:app
app = create_app()
