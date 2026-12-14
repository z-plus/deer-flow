"""Mini DeerFlow Gateway 的启动、生命周期与路由组装。"""

from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from dotenv import load_dotenv

from fastapi import FastAPI

from app.routers import runs, threads, auth
from app.auth.middleware import IdentityMiddleware
from app.auth.service import AuthService, load_secret
from mini_deerflow.persistence.users import MemoryUserStore
import asyncio
from mini_deerflow.streaming.database import DatabaseStreamBridge
from app.gateway.agent_runtime import ReloadingAgentRuntime
from mini_deerflow.agents import make_lead_agent
from mini_deerflow.models import create_chat_model
from mini_deerflow.persistence.provider import open_storage, drain_close
from mini_deerflow.runtime import RunManager
from mini_deerflow.streaming import MemoryStreamBridge
from mini_deerflow.tools import add
from mini_deerflow.tools.filesystem import create_filesystem_tools
from mini_deerflow.config import load_config
from mini_deerflow.skills.catalog import SkillCatalog
from mini_deerflow.subagents.runtime import SubagentRuntime
from mini_deerflow.subagents.task_tool import create_task_tool
from mini_deerflow.mcp.runtime import MCPRuntime
from mini_deerflow.sandbox.sandbox_provider import (
    get_sandbox_provider,
    shutdown_sandbox_provider,
)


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
    """数据库已就绪后创建身份服务；没有登录开关，HTTP 默认要求认证。

    用户仓库借用存储生命周期，不另建 Engine。密钥文件和 bcrypt 初始化
    是阻塞工作，放线程池，启动准备失败时由已有退出栈释放存储。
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
    app.state.model = create_chat_model(**app.state.config.model.model_dump())
    app.state.skills_catalog = SkillCatalog(
        app.state.config.skills.root, app.state.config.skills.enabled
    )
    return [add, *create_filesystem_tools()]


def _init_memory(app: FastAPI, stack: AsyncExitStack):
    """创建共享记忆后端；默认关闭，启用后使用独立提取客户端。

    先登记 aclose 再 start，启动失败也会清理。登记早于主 RunManager，
    退出时主 Run 先排空，随后记忆队列处理已接收素材，最后才关闭底层资源。
    这是可替换后端接口下的本地实现，文件根复用 sandbox.base_dir，
    不受启动工作目录影响；记忆不是某个 Thread 的 workspace 文件。
    """
    app.state.memory_manager = None
    if not app.state.config.memory.enabled:
        return
    from mini_deerflow.memory.local import LocalMemoryManager

    model_options = app.state.config.memory.extraction_model_options(
        app.state.config.model
    )
    # SDK 请求超时限制提取请求；close 等待消费者完成，不强杀 Python 线程。
    manager = LocalMemoryManager(
        app.state.config.sandbox.base_dir,
        app.state.config.memory,
        create_chat_model(**model_options),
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
    lead_tools.append(
        create_task_tool(
            service=app.state.subagent_runtime,
            config=app.state.config,
            tools=list(tools),
            catalog=app.state.skills_catalog,
            model_factory=lambda: create_chat_model(
                **app.state.config.model.model_dump()
            ),
        )
    )
    return lead_tools


async def _init_mcp(app: FastAPI, stack: AsyncExitStack, tools):
    """先登记关闭再发现工具；发现失败时已有资源也能逆序释放。

    MCP 登记早于子运行时和 Manager，因此关闭时两者先排空，最后才关闭
    其工具仍可能借用的 MCP 会话。共享对象只保存到 app.state，不写 State。
    """
    app.state.mcp_runtime = MCPRuntime(
        app.state.config.mcp, app.state.config.sandbox.base_dir
    )
    stack.push_async_callback(_close_resource, app.state.mcp_runtime.aclose)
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
        tools = await _init_mcp(app, stack, tools)
        tools = await _init_subagents(app, stack, tools)
        _init_agent_runtime(app, tools)
        _init_run_manager(app, stack)
        yield


def create_app() -> FastAPI:
    """创建并配置 FastAPI Gateway；运行时对象由 lifespan 初始化。"""

    app = FastAPI(title="Mini DeerFlow Teacher", lifespan=lifespan)
    app.add_middleware(IdentityMiddleware)
    # Pydantic 默认错误可包含 input；密码验证失败也不能把明文回显到响应。
    from fastapi.exceptions import RequestValidationError
    from fastapi.responses import JSONResponse, FileResponse

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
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
        return FileResponse(Path(__file__).resolve().parents[1] / "auth" / "index.html")

    app.include_router(auth.router)
    # 与 DeerFlow 一致：直接挂载各路由模块公开的 router 对象。
    app.include_router(runs.router)
    app.include_router(threads.router)
    return app


# Uvicorn 使用的模块级 ASGI 应用，例如：uvicorn app.gateway.app:app
app = create_app()
