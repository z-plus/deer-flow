"""Mini DeerFlow Gateway 的启动、生命周期与路由组装。"""

import os
from contextlib import asynccontextmanager, AsyncExitStack
from pathlib import Path

from fastapi import FastAPI

from app.routers import runs, threads, auth
from app.auth.middleware import IdentityMiddleware
from app.auth.service import AuthService, load_secret
from mini_deerflow.persistence.users import MemoryUserStore
import asyncio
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
from mini_deerflow.mcp.runtime import MCPRuntime
from mini_deerflow.tools import add, multiply, division
from dotenv import load_dotenv

from mini_deerflow.tools.filesystem import create_filesystem_tools

load_dotenv(override=True)


async def _close_resource(close):
    """退出时才创建关闭协程，先排空，再传播外层取消。

    AsyncExitStack 只负责调用顺序，不会让 close 自动具有取消保护。
    close 是绑定方法，不是提前创建的 close() 协程，避免启动失败时
    遗留一个未 await 的协程对象。同步关闭使用 stack.callback 登记。
    """
    await drain_close(close())


async def _init_storage(app: FastAPI, stack: AsyncExitStack):
    """进入存储上下文并登记最后退出；只在初始化完成后公开共享依赖。"""
    storage = await stack.enter_async_context(open_storage(app.state.config.database))
    app.state.checkpointer = storage.checkpointer
    app.state.run_store = storage.run_store
    app.state.conversation_store = storage.conversations
    app.state.user_store = getattr(storage, "users", None)


async def _init_auth(app: FastAPI):
    """借用统一存储创建身份服务；密钥和 bcrypt 放入线程池，避免阻塞循环。

    HTTP 用户由验证后的 JWT 和数据库状态确认；不是模型/请求体声明的身份。
    密钥保存工作根目录 auth/jwt_secret，不写入配置文件或 checkpoint。
    """
    users = (
        app.state.user_store if app.state.user_store is not None else MemoryUserStore()
    )
    secret_path = (
        Path(app.state.config.sandbox.base_dir).expanduser() / "auth" / "jwt_secret"
    )
    secret = await asyncio.to_thread(load_secret, secret_path)
    app.state.auth = AuthService(users, app.state.config.auth, secret)
    await app.state.auth.prepare()


def _init_stream_bridge(app: FastAPI, stack: AsyncExitStack):
    """登记事件桥：Manager 收尾仍要发布事件，桥关闭时数据库仍需可用。"""
    app.state.stream_bridge = (
        DatabaseStreamBridge(app.state.conversation_store)
        if app.state.conversation_store is not None
        else MemoryStreamBridge()
    )
    stack.push_async_callback(_close_resource, app.state.stream_bridge.close)


def _init_sandbox(app: FastAPI, stack: AsyncExitStack):
    """获取 Provider 后立即接管关闭责任；实际同步关闭晚于所有执行排空。"""
    app.state.sandbox_provider = get_sandbox_provider(app.state.config.sandbox_config())
    stack.callback(shutdown_sandbox_provider)


def _init_agent_dependencies(app: FastAPI):
    """创建模型、基础工具与技能目录；返回基础工具供父子 Agent 组装使用。"""
    credentials = {
        "api_key": os.getenv("API_KEY"),
        "base_url": os.getenv("BASE_URL"),
    }
    app.state.model = create_chat_model(
        **app.state.config.model.model_dump(), app_config=credentials
    )
    app.state.skills_catalog = SkillCatalog(
        app.state.config.skills.root, app.state.config.skills.enabled
    )
    return [add, multiply, division, *create_filesystem_tools()]


def _init_memory(app: FastAPI, stack: AsyncExitStack):
    """创建共享记忆后端，沿用作业模型凭据配置，但使用专用提取客户端。

    先登记 aclose，再 start，覆盖部分启动失败；服务属于 lifespan，不进入
    checkpoint。关闭顺序是主 Run 排空后再处理记忆待办，最后释放底层资源。
    例：A 对话提交偏好入队，后台提取落盘后，B 对话按可信 user_id 读取。
    """
    app.state.memory_manager = None
    if not app.state.config.memory.enabled:
        return
    from mini_deerflow.memory.local import LocalMemoryManager

    options = app.state.config.memory.extraction_model_options(app.state.config.model)
    credentials = {"api_key": os.getenv("API_KEY"), "base_url": os.getenv("BASE_URL")}
    manager = LocalMemoryManager(
        app.state.config.sandbox.base_dir,
        app.state.config.memory,
        create_chat_model(**options, app_config=credentials),
    )
    stack.push_async_callback(_close_resource, manager.aclose)
    manager.start()
    app.state.memory_manager = manager


async def _init_subagents(app: FastAPI, stack: AsyncExitStack, tools):
    """启动可选子运行时并登记退出，返回供主 Agent 使用的工具清单。"""
    # 不原地修改调用方的基础工具列表，子图始终只接收基础工具。
    lead_tools = list(tools)
    if not app.state.config.subagents.enabled:
        return lead_tools
    app.state.subagent_runtime = SubagentRuntime(
        app.state.config.subagents.max_concurrent
    )
    # 部分启动失败也由栈接管；stop 幂等，可与 start 的局部清理安全配合。
    stack.push_async_callback(_close_resource, app.state.subagent_runtime.stop)
    await app.state.subagent_runtime.start()
    credentials = {
        "api_key": os.getenv("API_KEY"),
        "base_url": os.getenv("BASE_URL"),
    }
    lead_tools.append(
        create_task_tool(
            service=app.state.subagent_runtime,
            config=app.state.config,
            tools=list(tools),
            catalog=app.state.skills_catalog,
            model_factory=lambda: create_chat_model(
                **app.state.config.model.model_dump(), app_config=credentials
            ),
        )
    )
    return lead_tools


async def _init_mcp(app: FastAPI, stack: AsyncExitStack, tools):
    """先登记关闭再发现工具，发现失败也会释放之前创建的依赖。

    MCP 早于子运行时和 Manager 登记，退出时先排空执行，再关闭它们借用的
    MCP 连接。Windows Selector 兼容由 MCPRuntime 内部负责，lifespan 只编排。

    例：原 tools=[add,multiply,...]，发现 math/multiply 后返回
    [add,multiply,...,mcp_math_multiply]。该基础清单再传给子图和主图，
    子图仍由 create_task_tool 按父技能策略过滤，不因接入 MCP 自动获得权限。
    """
    # 配置是数据，runtime 才拥有连接/Task；共享服务放 app.state，不能放 checkpoint。
    app.state.mcp_runtime = MCPRuntime(
        app.state.config.mcp, app.state.config.sandbox.base_dir
    )
    stack.push_async_callback(_close_resource, app.state.mcp_runtime.aclose)
    # 此处传绑定方法，不是提前调用 aclose()；真正退出时才创建关闭协程。
    # 登记在 await discover 前，覆盖发现到一半、初始化专属线程后失败等情况。
    # discover 返回的是工具对象列表，[*tools, *远端工具] 生成新清单，不修改入参。
    return [*tools, *await app.state.mcp_runtime.discover(tools)]


def _init_agent_runtime(app: FastAPI, tools):
    """组装初始图与每 Run 选图包装器；不在这里启动任务。"""
    agent = make_lead_agent(
        model=app.state.model,
        tools=tools,
        checkpointer=app.state.checkpointer,
        config=app.state.config,
        workspace_root=app.state.config.sandbox_config().base_dir,
        skills_catalog=app.state.skills_catalog,
        memory_manager=app.state.memory_manager,
    )
    app.state.agent = ReloadingAgentRuntime(
        config=app.state.config,
        model=app.state.model,
        tools=tools,
        checkpointer=app.state.checkpointer,
        agent=agent,
        skills_catalog=app.state.skills_catalog,
        memory_manager=app.state.memory_manager,
    )


def _init_run_manager(app: FastAPI, stack: AsyncExitStack):
    """最后登记 Manager，使主 Run、checkpoint 和终态写入最先排空。"""
    app.state.run_manager = RunManager(
        app.state.agent,
        app.state.stream_bridge,
        store=app.state.run_store,
    )
    stack.push_async_callback(_close_resource, app.state.run_manager.aclose)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """只编排依赖顺序；各初始化方法负责 app.state 赋值及退出责任登记。"""
    # .env 只承载凭据引用，策略仍来自 YAML。已有服务环境变量优先。
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    app.state.config = load_config()
    app.state.run_manager = None
    app.state.stream_bridge = None
    app.state.sandbox_provider = None
    app.state.subagent_runtime = None
    # 初始化顺序仍决定后进先出的退出顺序，不能因为封装就随意调换调用。
    async with AsyncExitStack() as stack:
        await _init_storage(app, stack)
        await _init_auth(app)
        _init_stream_bridge(app, stack)
        _init_sandbox(app, stack)
        tools = _init_agent_dependencies(app)
        _init_memory(app, stack)
        # MCP 工具必须先发现，随后子图基础工具与主图才能获得同一套定义。
        # 退出栈后进先出：Manager → SubagentRuntime → MCP → Memory → Provider → Bridge → DB。
        tools = await _init_mcp(app, stack, tools)
        tools = await _init_subagents(app, stack, tools)
        _init_agent_runtime(app, tools)
        _init_run_manager(app, stack)
        yield


def create_app() -> FastAPI:
    """创建并配置 FastAPI Gateway；运行时对象由 lifespan 初始化。"""

    app = FastAPI(title="Mini DeerFlow Backend", lifespan=lifespan)
    app.add_middleware(IdentityMiddleware)
    from fastapi.exceptions import RequestValidationError
    from fastapi.responses import JSONResponse, FileResponse

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        # 只返回字段位置/类型/原因，不能回显密码等验证失败的原始输入。
        return JSONResponse(
            {
                "detail": [
                    {k: e[k] for k in ("loc", "msg", "type")} for e in exc.errors()
                ]
            },
            status_code=422,
        )

    @app.get("/", include_in_schema=False)
    async def auth_page():
        """返回内置登录页面 HTML，供浏览器访问 Gateway 根路径时使用。"""
        return FileResponse(Path(__file__).resolve().parents[1] / "auth" / "index.html")

    app.include_router(auth.router)
    # 与 DeerFlow 一致：直接挂载各路由模块公开的 router 对象。
    app.include_router(runs.router)
    app.include_router(threads.router)
    return app


# Uvicorn 使用的模块级 ASGI 应用，例如：uvicorn app.gateway.app:app
app = create_app()
