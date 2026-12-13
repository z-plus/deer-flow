"""MCP 运行时：发现定义与持有连接分开，连接按身份隔离。

例：用户 U 的线程 T 两次调用 mcp_math_multiply，只创建一个会话；
另一个用户即使用同一 thread_id，也有独立会话。子 Agent 在独立循环中，
工具先桥接回资源所属循环，再复用该身份的会话，不跨循环使用 ClientSession。
通常复用 Gateway 循环；Windows Selector 下使用专属 Proactor 循环支持子进程。

每个会话由 owner Task 执行 async with client.session。创建和 __aexit__
发生在同一个 Task；调用方只是借用 session，不能越权退出它的 AnyIO 上下文。
"""

import asyncio
from builtins import ExceptionGroup
from concurrent.futures import Future
from copy import deepcopy
from dataclasses import dataclass, field
import re
from types import SimpleNamespace
from threading import Thread
import sys

from langchain.tools import ToolRuntime
from langchain_core.tools import StructuredTool

from mini_deerflow.runtime.cancellation import await_drained
from mini_deerflow.mcp.client import build_server_params
from mini_deerflow.sandbox.workspace import ThreadDataMiddleware, identity_key

_NAME = re.compile(r"^[A-Za-z0-9_-]+$")


@dataclass
class _Session:
    # ready 是初始化结果，不是底层任务；取消等待不能代表进程已经退出。
    ready: asyncio.Future
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    owner: asyncio.Task | None = None


class MCPRuntime:
    """生命周期级服务，所有连接与异步锁只在 self.loop 中使用。"""

    def __init__(self, config, workspace_root):
        self.config = config.model_copy(deep=True)
        self.workspace = ThreadDataMiddleware(workspace_root)
        self.loop = asyncio.get_running_loop()
        self._caller_loop = self.loop
        self._sessions = {}
        self._calls = set()
        self._definitions = {}
        self._closed = False
        self._thread = None

    async def _start(self):
        """Windows Selector 不能启动 stdio 子进程；仅此场景启用专属循环。

        CLI 为 psycopg 保留 Selector，本服务使用 Proactor，二者不相互修改
        全局 policy。启动通知只在 loop 已创建后完成，退出栈已提前接管关闭。
        """
        if (
            self._thread is not None
            or sys.platform != "win32"
            or not any(
                settings.enabled and settings.transport == "stdio"
                for settings in self.config.servers.values()
            )
        ):
            return
        if not isinstance(self.loop, asyncio.SelectorEventLoop):
            return
        ready = Future()

        def boot():
            loop = None
            try:
                loop = asyncio.ProactorEventLoop()
                asyncio.set_event_loop(loop)
                self.loop = loop
                loop.call_soon(ready.set_result, None)
                loop.run_forever()
            except BaseException as exc:
                if not ready.done():
                    ready.set_exception(exc)
                else:
                    raise
            finally:
                if loop is not None:
                    loop.run_until_complete(loop.shutdown_asyncgens())
                    loop.run_until_complete(loop.shutdown_default_executor())
                    loop.close()

        self._thread = Thread(target=boot, name="mini-mcp-proactor", daemon=True)
        try:
            self._thread.start()
        except BaseException:
            self._thread = None
            raise
        await await_drained(asyncio.wrap_future(ready))

    async def discover(self, local_tools):
        if self._closed:
            raise RuntimeError("MCP 服务已关闭")
        await self._start()
        if asyncio.get_running_loop() is not self.loop:
            return await self._across(lambda: self._discover(local_tools))
        return await self._discover(local_tools)

    async def _discover(self, local_tools):
        """服务启动时一次发现；失败阻止启动，不公开半套工具。

        发现连接只用于 list_tools，退出 async with 立即关闭。缓存的是定义，
        不是这条已关闭连接上的工具闭包。调用时重新绑定到身份会话。
        """
        from langchain_mcp_adapters.client import MultiServerMCPClient
        from langchain_mcp_adapters.tools import load_mcp_tools

        result, names = [], {tool.name for tool in local_tools}
        for server, settings in self.config.servers.items():
            if not _NAME.fullmatch(server):
                raise ValueError("MCP server 名称只能包含字母、数字、下划线和短横线")
            if not settings.enabled:
                continue
            client = MultiServerMCPClient({server: build_server_params(settings)})
            # timeout 限制发现等待；退出 MCP 上下文仍在当前 Task 内完成。
            async with asyncio.timeout(self.config.init_timeout_seconds):
                async with client.session(server) as session:
                    tools = await load_mcp_tools(session)
            definitions = {}
            for tool in tools:
                name = f"mcp_{server}_{tool.name}"
                if not _NAME.fullmatch(tool.name) or len(name) > 64 or name in names:
                    raise ValueError(f"MCP 工具名称非法或重名：{name!r}")
                schema = tool.args_schema
                if not isinstance(schema, dict) or schema.get("type") != "object":
                    raise ValueError("MCP 工具必须使用对象参数 schema")
                # runtime 属于框架隐藏参数，不能被外部工具占用。
                properties = schema.get("properties", {})
                if not isinstance(properties, dict):
                    raise ValueError("MCP 参数 schema 的 properties 必须为对象")
                if "runtime" in properties:
                    raise ValueError("MCP 工具不能声明保留参数 runtime")
                definitions[tool.name] = deepcopy(schema)
                names.add(name)
                result.append(self._wrap(server, tool, name))
            self._definitions[server] = definitions
        return result

    def _wrap(self, server, remote, name):
        """保留远端 schema；runtime 注解供 ToolNode 隐藏注入。

        模型只看到远端业务参数。同步和异步入口调用同一执行方法，结果保留
        adapter 的 (content, artifact)，不能在此提前转换为字符串而丢失结构。
        """

        async def acall(runtime: ToolRuntime[dict], **arguments):
            if self._closed:
                raise RuntimeError("MCP 服务已关闭")
            identity = self._identity(runtime)

            def operation():
                return self._call(server, remote.name, identity, arguments)

            if asyncio.get_running_loop() is self.loop:
                return await operation()
            # 子图循环不能直接 await 另一个 loop 的锁或 Session。
            # concurrent Future 只用于跨线程通知，真实 Task 由 Gateway 持有。
            return await self._across(operation)

        def call(runtime: ToolRuntime[dict], **arguments):
            if self._closed:
                raise RuntimeError("MCP 服务已关闭")
            identity = self._identity(runtime)
            try:
                current = asyncio.get_running_loop()
            except RuntimeError:
                current = None
            if current is self.loop:
                raise RuntimeError(
                    "Gateway 循环不能同步阻塞 MCP 调用，请使用异步 Agent"
                )
            return self._submit(
                lambda: self._call(server, remote.name, identity, arguments)
            ).result()

        return StructuredTool(
            name=name,
            description=remote.description,
            args_schema=deepcopy(remote.args_schema),
            func=call,
            coroutine=acall,
            response_format="content_and_artifact",
            metadata={"mcp_server": server, "mcp_tool": remote.name},
        )

    @staticmethod
    def _identity(runtime):
        context = runtime.context
        if not isinstance(context, dict):
            raise ValueError("MCP 需要可信 context")
        identity = {key: context.get(key) for key in ("user_id", "thread_id")}
        for value in identity.values():
            identity_key(value)  # 校验，不从模型参数或 checkpoint 补造身份。
        return identity

    def _submit(self, operation):
        """自行桥接而非直接取消 run_coroutine_threadsafe 的返回 Future。

        取消通知必须在 Gateway 上的真实协程 finally 结束后才完成；否则子图
        以为工具已退出，实际连接调用还在后台。Future.set_running_or_notify_cancel
        禁止调用方直接 cancel 通知，取消通过显式 Task.cancel 传递。
        """
        receipt = Future()
        receipt.set_running_or_notify_cancel()
        holder = {}

        async def run():
            try:
                value = await operation()
            except BaseException as exc:
                receipt.set_exception(exc)
            else:
                receipt.set_result(value)

        def start():
            holder["task"] = self.loop.create_task(run())

        self.loop.call_soon_threadsafe(start)
        receipt.cancel_operation = lambda: self.loop.call_soon_threadsafe(
            lambda: holder["task"].cancel() if "task" in holder else None
        )
        return receipt

    async def _across(self, operation):
        receipt = self._submit(operation)
        future = asyncio.wrap_future(receipt)
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            receipt.cancel_operation()
            # 等待真实 Gateway 操作完成清理，再继续传播子图取消。
            try:
                await await_drained(future)
            except BaseException:
                pass
            raise

    async def _owner(self, entry, server, connection, identity):
        from langchain_mcp_adapters.client import MultiServerMCPClient
        from langchain_mcp_adapters.tools import load_mcp_tools

        try:
            if connection["transport"] == "stdio":
                # 在 owner 中准备目录：调用方即使在 mkdir 期间取消，也已有
                # owner 可供排空，不会留下 ready 永远未完成的半初始化缓存。
                paths = await asyncio.to_thread(
                    self.workspace.before_agent, {}, SimpleNamespace(context=identity)
                )
                workspace = paths["thread_data"]["workspace_path"]
                connection["cwd"] = workspace
                connection["env"] = {
                    key: workspace for key in ("TMPDIR", "TMP", "TEMP")
                }
            client = MultiServerMCPClient({server: connection})
            async with client.session(server) as session:
                tools = {tool.name: tool for tool in await load_mcp_tools(session)}
                actual = {name: tool.args_schema for name, tool in tools.items()}
                if actual != self._definitions[server]:
                    raise RuntimeError("MCP 工具定义已变化，请重启以重新发现")
                entry.ready.set_result(tools)
                await (
                    entry.stop.wait()
                )  # owner 保持存活，关闭时仍由本 Task 退出上下文。
        except BaseException as exc:
            if not entry.ready.done():
                entry.ready.set_exception(exc)
            elif not isinstance(exc, asyncio.CancelledError):
                # 已建立连接的退出错误保留到 owner，由关闭方读取。
                raise

    async def _retire(self, key, entry):
        """先摘除旧绑定再关闭；并发创建的新绑定不能被旧清理误删。"""
        if self._sessions.get(key) is entry:
            self._sessions.pop(key, None)
        entry.stop.set()
        if not entry.ready.done():
            entry.owner.cancel()  # 初始化卡住时唤醒 owner，让它在自身 Task 内清理。
        try:
            await await_drained(entry.owner)
        except asyncio.CancelledError:
            if not entry.owner.cancelled():
                raise
        if entry.ready.done() and not entry.ready.cancelled():
            entry.ready.exception()  # 取走初始化异常，避免无人读取 Future。

    async def _call(self, server, tool_name, identity, arguments):
        if self._closed:
            raise RuntimeError("MCP 服务已关闭")
        # 每次协议调用也有明确所有者。关闭服务先取消、排空调用，再关闭连接，
        # 即使嵌入使用方没有 RunManager，也不会让 session 退出与调用并发竞态。
        task = self.loop.create_task(
            self._execute(server, tool_name, identity, arguments)
        )
        self._calls.add(task)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            task.cancel()
            try:
                await await_drained(task)
            except BaseException:
                pass
            raise
        finally:
            self._calls.discard(task)

    async def _execute(self, server, tool_name, identity, arguments):
        """同一身份首次创建、后续复用；创建 owner 前没有 await，避免重复创建。"""
        key = (identity["user_id"], identity["thread_id"], server)
        entry = self._sessions.get(key)
        if entry is None:
            if len(self._sessions) >= self.config.max_sessions:
                raise RuntimeError("MCP 会话容量已满，请重启释放缓存会话")
            entry = _Session(self.loop.create_future())
            self._sessions[key] = entry
            connection = build_server_params(self.config.servers[server])
            entry.owner = self.loop.create_task(
                self._owner(entry, server, connection, identity)
            )
        # 同一会话串行调用，便于超时后整体退休而不影响该会话的其他在途调用。
        async with entry.lock:
            if self._sessions.get(key) is not entry:
                raise RuntimeError("MCP 会话已退休，请重新调用工具")
            try:
                async with asyncio.timeout(self.config.init_timeout_seconds):
                    tools = await asyncio.shield(entry.ready)
                async with asyncio.timeout(self.config.call_timeout_seconds):
                    return await tools[tool_name].coroutine(**arguments)
            except BaseException:
                # 错误/取消都退休连接；保留原始异常，交既有工具错误中间件处理。
                # 不重试远端调用，超时或取消不等于远端副作用已经回滚。
                try:
                    await self._retire(key, entry)
                except BaseException:
                    pass
                raise

    async def aclose(self):
        # 直接嵌入使用时也保留取消保护；先关闭全部会话、退出专属线程，
        # 再把外层取消交还调用方。Gateway 的 ExitStack 另有同样的外层保护。
        await await_drained(self._shutdown())

    async def _shutdown(self):
        if self._thread is None:
            return await self._close()
        thread = self._thread
        try:
            if self.loop is self._caller_loop:
                await self._close()  # worker 创建失败时，绝不能停止 Gateway 循环。
            elif self.loop.is_running():
                await self._across(self._close)
        finally:
            if self.loop is not self._caller_loop and self.loop.is_running():
                self.loop.call_soon_threadsafe(self.loop.stop)
            # join 是阻塞等待，放在线程池；排空后再返回，不遗留 MCP 循环。
            await await_drained(asyncio.to_thread(thread.join))

    async def _close(self):
        self._closed = True
        calls = list(self._calls)
        for task in calls:
            task.cancel()
        await await_drained(asyncio.gather(*calls, return_exceptions=True))
        # Gateway 先排空主 Run 和子运行时，再到这里关闭缓存会话。
        errors = []
        for key, entry in list(self._sessions.items()):
            try:
                await self._retire(key, entry)
            except Exception as exc:
                errors.append(exc)
        if errors:
            raise ExceptionGroup("MCP 会话关闭失败", errors)
