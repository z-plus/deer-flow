"""MCP 运行时：发现定义与持有连接分开，连接按身份隔离。

例：用户 U 的线程 T 两次调用 mcp_math_multiply，只创建一个会话；
另一个用户即使用同一 thread_id，也有独立会话。子 Agent 在独立循环中，
工具先桥接回资源所属循环，再复用该身份的会话，不跨循环使用 ClientSession。
通常复用 Gateway 循环；Windows Selector 下使用专属 Proactor 循环支持子进程。

每个会话由 owner Task 执行 async with client.session。创建和 __aexit__
发生在同一个 Task；调用方只是借用 session，不能越权退出它的 AnyIO 上下文。

完整调用例（先按这个例子，再读下面的方法）：
    1. Gateway 启动调用 discover，临时连接 math 服务，发现 multiply(a, b)。
       临时连接关闭，只把参数定义和 mcp_math_multiply 工具交给 Agent。
    2. 主模型请求 mcp_math_multiply(a=6, b=7)，ToolNode 隐藏注入 runtime。
       runtime.context 中的身份为 user_id="U"、thread_id="T"，模型不能填写它。
    3. acall → _call → _execute，用 ("U", "T", "math") 查缓存。
       没有会话就创建 entry 和 _owner Task；调用方等待 entry.ready。
    4. _owner 启动真正的 MCP 会话，核对工具定义，ready.set_result(tools)。
       此后 owner 等待 stop 信号，调用方借用 tools 执行 multiply，得到 42。
    5. 同一身份下次调用复用 entry；不同用户或不同 thread 使用其他 entry。
    6. Gateway 关闭：先排空主/子 Agent，再 aclose；通知 stop，等待 owner
       在它自己的 Task 内退出 async with；最后关闭可能存在的专属循环线程。

取消例：子 Agent 正在调用远端工具 → 子图取消 → _across 请求取消资源循环
上的真实调用 → _execute 退休连接并排空 owner → 完成跨线程通知 → 传播取消。
不能只把通知 Future 标记为取消，就认为远端协议调用和资源清理已完成。

阅读顺序：discover/_discover → _wrap → _call/_execute → _owner/_retire；
最后读 _submit/_across 的跨循环桥接，以及 _start/_shutdown 的 Windows 兼容。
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

# 外部服务给出的名称会进入模型工具清单，不能原样接收换行、路径或标记文本。
# fullmatch 要求整个名称都满足规则，而不是只有其中一段满足规则。
_NAME = re.compile(r"^[A-Za-z0-9_-]+$")


@dataclass
class _Session:
    """一条身份会话的控制记录，不是 MCP SDK 的 ClientSession 本体。

    ready：owner 将已绑定真实会话的工具字典交给调用者的一次性通知。
    stop：退休时设置，唤醒 owner，让它自行退出 SDK 上下文。
    lock：同一身份会话的工具调用串行，其他身份会话仍可并发。
    owner：真正拥有 SDK 上下文的 Task，必须等待它结束才算清理完成。
    """

    # asyncio.Future 只在资源所属循环内使用。和下文跨线程的 concurrent
    # Future 不同；不能把这里的 Future 直接拿到子 Agent 循环里 await。
    ready: asyncio.Future
    # default_factory 为每个 entry 创建独立 Event/Lock，避免所有会话共用一把锁。
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    owner: asyncio.Task | None = None


class MCPRuntime:
    """生命周期级服务，所有连接与异步锁只在 self.loop 中使用。"""

    def __init__(self, config, workspace_root):
        # 深拷贝启动快照：外部修改配置对象不能改变已经建立连接的服务器参数。
        self.config = config.model_copy(deep=True)
        # 复用已有目录算法，不在 MCP 模块再发明另一套用户/thread 路径。
        self.workspace = ThreadDataMiddleware(workspace_root)
        # get_running_loop 不创建循环；要求此服务在异步 lifespan 中构造。
        self.loop = asyncio.get_running_loop()
        # 记录最初的 Gateway 循环。Windows 可能替换 self.loop，但关闭时绝不能
        # 因为启动失败而误停原 Gateway；_shutdown 用此引用区分两者。
        self._caller_loop = self.loop
        # key=(user_id, thread_id, server)，value=_Session；也包含正在初始化的记录。
        self._sessions = {}
        # 真实协议调用 Task 的强引用，用于主动关闭时取消并等待全部调用。
        self._calls = set()
        # server -> {远端原始工具名: 参数 schema}，不保存发现阶段的活连接。
        self._definitions = {}
        # 关闭后拒绝新调用；_thread 只有 Windows Selector + stdio 时才会创建。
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
        # concurrent.futures.Future 可在线程之间传递启动结果。它只表示“循环
        # 已经开始工作”，不表示某个 MCP server 已连接成功。
        ready = Future()

        def boot():
            loop = None
            try:
                loop = asyncio.ProactorEventLoop()
                # 把新循环登记为当前工作线程的循环，不修改 Gateway 的全局策略。
                asyncio.set_event_loop(loop)
                self.loop = loop
                # call_soon 将通知排到循环的第一轮执行，避免线程刚创建循环、
                # 还没开始 run_forever，就向 Gateway 宣称已经可以提交工作。
                loop.call_soon(ready.set_result, None)
                # 此调用阻塞的是 MCP 工作线程；Gateway 线程仍可处理 HTTP/SSE。
                loop.run_forever()
            except BaseException as exc:
                if not ready.done():
                    ready.set_exception(exc)
                else:
                    raise
            finally:
                if loop is not None:
                    # run_forever 被 stop 唤醒后，先收尾异步生成器，再等线程池任务
                    # 退出，最后关闭循环本身。loop.close 不会代替前两步排空资源。
                    loop.run_until_complete(loop.shutdown_asyncgens())
                    loop.run_until_complete(loop.shutdown_default_executor())
                    loop.close()

        self._thread = Thread(target=boot, name="mini-mcp-proactor", daemon=True)
        try:
            self._thread.start()
        except BaseException:
            self._thread = None
            raise
        # wrap_future 把跨线程通知接到当前 Gateway 循环；await 会挂起等待，
        # 不阻塞整个事件循环。即使启动等待被取消，也先收齐启动结果以便关闭。
        await await_drained(asyncio.wrap_future(ready))

    async def discover(self, local_tools):
        """Gateway 使用的入口：先准备资源循环，再把发现工作送到正确循环。"""
        if self._closed:
            raise RuntimeError("MCP 服务已关闭")
        await self._start()
        if asyncio.get_running_loop() is not self.loop:
            # 传函数而不是提前执行 _discover，确保协程在目标循环中创建/执行。
            return await self._across(lambda: self._discover(local_tools))
        return await self._discover(local_tools)

    async def _discover(self, local_tools):
        """服务启动时一次发现；失败阻止启动，不公开半套工具。

        发现连接只用于 list_tools，退出 async with 立即关闭。缓存的是定义，
        不是这条已关闭连接上的工具闭包。调用时重新绑定到身份会话。
        """
        from langchain_mcp_adapters.client import MultiServerMCPClient
        from langchain_mcp_adapters.tools import load_mcp_tools

        # names 同时包括本地工具和已接入的远端工具，防止重复注册覆盖已有工具。
        result, names = [], {tool.name for tool in local_tools}
        for server, settings in self.config.servers.items():
            if not _NAME.fullmatch(server):
                raise ValueError("MCP server 名称只能包含字母、数字、下划线和短横线")
            if not settings.enabled:
                continue
            client = MultiServerMCPClient({server: build_server_params(settings)})
            # client 是连接配置入口；进入 session 才真正启动进程/建立协议连接。
            # timeout 限制发现等待；退出 MCP 上下文仍在当前 Task 内完成。
            async with asyncio.timeout(self.config.init_timeout_seconds):
                async with client.session(server) as session:
                    # adapter 内部调用 MCP list_tools，并把定义变为 LangChain 工具。
                    # 这里得到的工具仍绑定临时 session，后面不能直接拿它执行业务。
                    tools = await load_mcp_tools(session)
            definitions = {}
            for tool in tools:
                name = f"mcp_{server}_{tool.name}"
                # 例如 math/multiply 导出为 mcp_math_multiply；前缀用于区别服务器，
                # 仍需检查最终名字碰撞（不同拼接组合也可能得到同名）。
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
            # 直到整次发现成功返回，Gateway 才拿到完整 result 并创建 Agent。
        return result

    def _wrap(self, server, remote, name):
        """保留远端 schema；runtime 注解供 ToolNode 隐藏注入。

        模型只看到远端业务参数。同步和异步入口调用同一执行方法，结果保留
        adapter 的 (content, artifact)，不能在此提前转换为字符串而丢失结构。
        """

        async def acall(runtime: ToolRuntime[dict], **arguments):
            # arguments 是模型填写的 a、b 等业务参数；runtime 由 ToolNode 注入。
            # 关闭检查放在桥接前，避免向已经停止的资源循环提交无法完成的工作。
            if self._closed:
                raise RuntimeError("MCP 服务已关闭")
            identity = self._identity(runtime)

            def operation():
                # 闭包记住 server 和远端原名，模型无法通过参数切换目标服务器。
                return self._call(server, remote.name, identity, arguments)

            if asyncio.get_running_loop() is self.loop:
                # 同循环直接 await，不需要多做一次跨线程调度。
                return await operation()
            # 子图循环不能直接 await 另一个 loop 的锁或 Session。
            # concurrent Future 只用于跨线程通知，真实 Task 由资源循环持有。
            return await self._across(operation)

        def call(runtime: ToolRuntime[dict], **arguments):
            # 同步 Agent 使用这个入口；通常由框架在线程池中调用。
            if self._closed:
                raise RuntimeError("MCP 服务已关闭")
            identity = self._identity(runtime)
            try:
                current = asyncio.get_running_loop()
            except RuntimeError:
                # 普通同步工作线程可能没有事件循环，这是允许的执行场景。
                current = None
            if current is self.loop:
                raise RuntimeError(
                    "Gateway 循环不能同步阻塞 MCP 调用，请使用异步 Agent"
                )
            return self._submit(
                lambda: self._call(server, remote.name, identity, arguments)
            ).result()
            # .result() 阻塞当前同步调用线程，直到真实协议操作完成；异步路径
            # 必须使用上面的 acall，否则会占住事件循环线程造成自等死锁。

        return StructuredTool(
            # 模型可见的是带前缀的名称，远端调用使用 remote.name 原名。
            name=name,
            description=remote.description,
            # 保留服务端 JSON Schema；深拷贝防止调用方修改影响发现快照。
            args_schema=deepcopy(remote.args_schema),
            # 一个工具的同步/异步两种执行方式，模型不会看见两个独立工具。
            func=call,
            coroutine=acall,
            # adapter 返回 (content, artifact)；ToolNode 用它构造配对 ToolMessage，
            # content 给模型读取，artifact 保留结构化结果，不能提前 str 整个元组。
            response_format="content_and_artifact",
            # 静态来源标记，不是可执行连接，也不等于授予用户访问该服务器的权限。
            metadata={"mcp_server": server, "mcp_tool": remote.name},
        )

    @staticmethod
    def _identity(runtime):
        """只从可信运行 context 取身份；模型参数没有 user_id/thread_id 入口。"""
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
        # 进入 RUNNING 状态后，外部 receipt.cancel() 不会把通知提前结束。
        # 真正取消操作的入口是下面的 cancel_operation，完成通知要晚于真实清理。
        receipt.set_running_or_notify_cancel()
        # holder 留住目标循环创建的 Task；用字典让两个嵌套函数共享这个引用。
        holder = {}

        async def run():
            try:
                value = await operation()
            except BaseException as exc:
                # CancelledError 也属于 BaseException。这里把原异常转交给等待者，
                # 不是把取消当成成功吞掉；future 的 await/result 会再次抛出它。
                receipt.set_exception(exc)
            else:
                receipt.set_result(value)

        def start():
            # create_task 只能在所属循环里调用；这里只负责启动，run 持有执行过程。
            holder["task"] = self.loop.create_task(run())

        # 当前线程可能是子图线程。threadsafe 负责唤醒资源循环执行 start，
        # 普通 call_soon 不提供这种跨线程提交保证。
        self.loop.call_soon_threadsafe(start)
        # 取消也送到目标循环，不能在调用方线程直接操作另一个循环的 Task。
        receipt.cancel_operation = lambda: self.loop.call_soon_threadsafe(
            lambda: holder["task"].cancel() if "task" in holder else None
        )
        return receipt

    async def _across(self, operation):
        """异步跨循环桥接；调用者挂起等待，目标循环继续执行真正的协议操作。"""
        receipt = self._submit(operation)
        # 这里创建的是调用者循环中的 asyncio.Future，与 receipt 链接结果。
        future = asyncio.wrap_future(receipt)
        try:
            # shield 只保护完成通知，避免外层取消把它提前标记 done；业务取消
            # 仍会进入 except，显式通知目标 Task，并等待真实清理结束。
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            receipt.cancel_operation()
            # await_drained 会抵抗清理期间重复的外层取消，保留 Future 强引用。
            # 等待资源循环的操作完成清理，再继续传播本次原始取消。
            try:
                await await_drained(future)
            except BaseException:
                # 清理返回的异常不覆盖调用者原本的取消；下面裸 raise 重抛原取消。
                pass
            raise

    async def _owner(self, entry, server, connection, identity):
        """一条缓存会话一个长期 Task：初始化 → 发 ready → 等 stop → 退出上下文。

        ready 让业务调用可以开始；stop 让 owner 可以结束。两者职责不同。
        不能 set_result 后就 return，否则 async with 会立即关闭刚借出的会话。
        """
        from langchain_mcp_adapters.client import MultiServerMCPClient
        from langchain_mcp_adapters.tools import load_mcp_tools

        try:
            if connection["transport"] == "stdio":
                # 在 owner 中准备目录：调用方即使在 mkdir 期间取消，也已有
                # owner 可供排空，不会留下 ready 永远未完成的半初始化缓存。
                paths = await asyncio.to_thread(
                    # before_agent 是同步目录操作。to_thread 执行它并 await 结果，
                    # 避免 mkdir/resolve 阻塞协议循环。此处只借用已有路径算法。
                    self.workspace.before_agent,
                    {},
                    SimpleNamespace(context=identity),
                )
                workspace = paths["thread_data"]["workspace_path"]
                connection["cwd"] = workspace
                connection["env"] = {
                    # 约定常见临时目录位置；这不是进程安全隔离，也不能限制
                    # 恶意 MCP 服务读取宿主机其他位置。SDK 另会处理默认继承环境。
                    key: workspace
                    for key in ("TMPDIR", "TMP", "TEMP")
                }
            client = MultiServerMCPClient({server: connection})
            async with client.session(server) as session:
                # 重新绑定工具到真正的身份 session，不能调用发现阶段的旧闭包。
                tools = {tool.name: tool for tool in await load_mcp_tools(session)}
                actual = {name: tool.args_schema for name, tool in tools.items()}
                if actual != self._definitions[server]:
                    # 模型看到的是启动时 schema，服务端变更后拒绝旧图继续调用，
                    # 防止参数含义变化。当前课次用重启刷新，而非在线替换旧工具。
                    raise RuntimeError("MCP 工具定义已变化，请重启以重新发现")
                entry.ready.set_result(tools)
                # 这是向等待 _execute 的协程交付工具字典；并不结束 owner Task。
                await (
                    entry.stop.wait()
                )  # owner 保持存活，关闭时仍由本 Task 退出上下文。
        except BaseException as exc:
            if not entry.ready.done():
                # 初始化阶段失败：唤醒 ready 的等待者，让它得到真实异常，
                # 否则业务协程会一直等一个永远不可能成功的初始化通知。
                entry.ready.set_exception(exc)
            elif not isinstance(exc, asyncio.CancelledError):
                # 已建立连接的退出错误保留到 owner，由关闭方读取。
                raise

    async def _retire(self, key, entry):
        """先摘除旧绑定再关闭；并发创建的新绑定不能被旧清理误删。"""
        if self._sessions.get(key) is entry:
            # 比较对象身份而非仅比较 key，旧 owner 的清理不能删除后来新建的会话。
            self._sessions.pop(key, None)
        entry.stop.set()
        # 正常会话靠 stop 自行退出；初始化尚未 ready 的 owner 还没等 stop，
        # 所以还需 cancel 唤醒它。不把 ready.cancel 当作取消真实连接的替代品。
        if not entry.ready.done():
            entry.owner.cancel()  # 初始化卡住时唤醒 owner，让它在自身 Task 内清理。
        try:
            await await_drained(entry.owner)
        except asyncio.CancelledError:
            if not entry.owner.cancelled():
                # owner 自身被取消且已排空是预期结果；若取消来自等待者，
                # 而 owner 并非 cancelled，则仍要向上传播，不伪装正常关闭。
                raise
        if entry.ready.done() and not entry.ready.cancelled():
            # .exception() 读取异常对象，不主动重抛；没有等待者时也能避免
            # “Future exception was never retrieved” 警告。cancelled Future 不能读取。
            entry.ready.exception()  # 取走初始化异常，避免无人读取 Future。

    async def _call(self, server, tool_name, identity, arguments):
        """为一次业务调用登记独立 Task；负责调用级生命周期，不负责会话复用。"""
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
            # shield 保护了子 Task 不被自动取消，所以这里必须显式 cancel。
            # cancel 只发送请求，await_drained 才负责等待 finally/会话退休完成。
            task.cancel()
            try:
                await await_drained(task)
            except BaseException:
                pass
            raise
        finally:
            # 无论成功、失败还是取消都移除登记，集合不会积累历史调用。
            self._calls.discard(task)

    async def _execute(self, server, tool_name, identity, arguments):
        """同一身份首次创建、后续复用；创建 owner 前没有 await，避免重复创建。"""
        key = (identity["user_id"], identity["thread_id"], server)
        # 例如 (U,T,math) 和 (V,T,math) 是两条连接，避免跨用户共享有状态会话。
        entry = self._sessions.get(key)
        if entry is None:
            if len(self._sessions) >= self.config.max_sessions:
                raise RuntimeError("MCP 会话容量已满，请重启释放缓存会话")
            entry = _Session(self.loop.create_future())
            # 先登记“初始化中”记录，再启动 owner。到这里没有 await，当前循环
            # 的另一个调用无法插入同一 key 并重复创建进程。后续调用等待同一个 ready。
            self._sessions[key] = entry
            connection = build_server_params(self.config.servers[server])
            entry.owner = self.loop.create_task(
                self._owner(entry, server, connection, identity)
            )
        # 同一会话串行调用，便于超时后整体退休而不影响该会话的其他在途调用。
        async with entry.lock:
            # 等锁期间另一个调用可能失败并退休连接，拿到锁后要再次核对所有权。
            if self._sessions.get(key) is not entry:
                raise RuntimeError("MCP 会话已退休，请重新调用工具")
            try:
                async with asyncio.timeout(self.config.init_timeout_seconds):
                    # 多个调用共享 ready，不能让一个等待超时直接 cancel 共享 Future。
                    # 初始化失败/超时后由 except 退休真实 owner。
                    tools = await asyncio.shield(entry.ready)
                async with asyncio.timeout(self.config.call_timeout_seconds):
                    # tools 的 key 是远端原名。直接执行 adapter coroutine 得到
                    # (content, artifact)，由外层 StructuredTool 完成消息封装。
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
        """先让资源循环关闭所有协议资源，再停止循环线程；顺序不能颠倒。"""
        if self._thread is None:
            return await self._close()
        thread = self._thread
        try:
            if self.loop is self._caller_loop:
                await self._close()  # worker 创建失败时，绝不能停止 Gateway 循环。
            elif self.loop.is_running():
                # Windows 独立循环：_close 中的锁、Future、owner 都属于该循环，
                # 所以不能直接在 Gateway await _close，仍需跨循环桥接。
                await self._across(self._close)
        finally:
            if self.loop is not self._caller_loop and self.loop.is_running():
                self.loop.call_soon_threadsafe(self.loop.stop)
            # join 是阻塞等待，放在线程池；排空后再返回，不遗留 MCP 循环。
            await await_drained(asyncio.to_thread(thread.join))

    async def _close(self):
        """只在资源所属循环执行：拒绝新调用 → 排空调用 → 逐个关闭缓存会话。"""
        self._closed = True
        calls = list(self._calls)
        # 复制集合，避免任务 finally 正在 discard 时改变迭代对象。
        for task in calls:
            task.cancel()
        # gather 同时等待已登记调用。return_exceptions=True 确保一个失败/取消
        # 不让等待提前抛出、跳过其他任务；这些结果仍由各自调用方接收。
        await await_drained(asyncio.gather(*calls, return_exceptions=True))
        # Gateway 先排空主 Run 和子运行时，再到这里关闭缓存会话。
        errors = []
        for key, entry in list(self._sessions.items()):
            try:
                await self._retire(key, entry)
            except Exception as exc:
                errors.append(exc)
        if errors:
            # 所有会话都尝试关闭后才汇总错误，而不是第一个失败就停止后续清理。
            raise ExceptionGroup("MCP 会话关闭失败", errors)
