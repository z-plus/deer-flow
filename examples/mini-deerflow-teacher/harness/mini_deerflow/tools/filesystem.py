"""模型工具只负责参数与读后写策略，实际 I/O 统一委托 Sandbox。

对应生产 sandbox/tools.py。这里不再 import pathlib、subprocess 或 LocalSandbox：
远程 Provider 接入后工具无需替换。runtime 是框架注入的身份与 State。
"""

import asyncio
import hashlib
import json

from langchain.tools import ToolRuntime
from langchain_core.tools import StructuredTool

from mini_deerflow.sandbox.middleware import sandbox_from_runtime


def _marks(runtime):
    """读证据绑定本次 Run 和 Sandbox ID，不能跨执行环境复用。"""
    if not isinstance(runtime.context, dict):
        raise RuntimeError("读后写保护需要字典 context")
    return runtime.context.setdefault("_file_read_marks", {})


def _digest(content):
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _require_read(runtime, sandbox, path):
    """远程文件也可读取并校验 hash，不依赖本机 Path.exists()。"""
    try:
        content = sandbox.read_file(path)
    except FileNotFoundError:
        return
    if _marks(runtime).get((sandbox.id, path)) != _digest(content):
        raise PermissionError("修改已有文件前必须先用 read_file 读取当前版本")


def read_file(
    runtime: ToolRuntime[dict],
    path: str,
    description: str = "",
    start_line: int | None = None,
    end_line: int | None = None,
) -> str:
    """读取 UTF-8 文件；使用 /mnt/user-data/workspace 等虚拟路径。行号从 1 开始且包含末行。"""
    if (
        start_line is not None
        and start_line < 1
        or end_line is not None
        and end_line < (start_line or 1)
    ):
        raise ValueError("行范围不合法")
    # 技能是操作员维护的只读资源，不属于用户可写 workspace。
    # 本课由目录服务读取；未来 RemoteSandbox 需增加技能投影，不能传宿主路径。
    # 这个分支只存在于 read_file；写工具仍由 Sandbox 拒绝 /mnt/skills。
    if path == "/mnt/skills" or path.startswith("/mnt/skills/"):
        catalog = runtime.context.get("_skills_catalog")
        if catalog is None:
            raise PermissionError("技能目录未初始化")
        content = catalog.read(path)
        selected = (
            "\n".join(content.splitlines()[(start_line or 1) - 1 : end_line])
            if start_line is not None or end_line is not None
            else content
        )
        return selected[:50000] + (
            "\n[内容截断；请分段读取]" if len(selected) > 50000 else ""
        )
    sandbox = sandbox_from_runtime(runtime)
    with sandbox.file_lock:
        content = sandbox.read_file(path)
        selected = (
            sandbox.read_file(path, start_line, end_line)
            if start_line is not None or end_line is not None
            else content
        )
        if len(selected) > 50000:
            return selected[:50000] + "\n[内容截断；请分段读取]"
        _marks(runtime)[(sandbox.id, path)] = _digest(content)
        return selected


def write_file(
    runtime: ToolRuntime[dict],
    path: str,
    content: str,
    description: str = "",
    append: bool = False,
) -> str:
    """创建、覆盖或追加文件；修改已有文件前必须先读当前版本，写后需重读。"""
    if len(content.encode("utf-8")) > 80000:
        raise ValueError("单次写入不能超过 80 KB")
    sandbox = sandbox_from_runtime(runtime)
    with sandbox.file_lock:
        _require_read(runtime, sandbox, path)
        sandbox.write_file(path, content, append)
        _marks(runtime).pop((sandbox.id, path), None)
    return "OK"


def str_replace(
    runtime: ToolRuntime[dict],
    path: str,
    old_str: str,
    new_str: str,
    description: str = "",
    replace_all: bool = False,
) -> str:
    """精确编辑文本；默认要求匹配一次，replace_all=True 替换全部。先读取当前版本。"""
    sandbox = sandbox_from_runtime(runtime)
    with sandbox.file_lock:
        _require_read(runtime, sandbox, path)
        content = sandbox.read_file(path)
        if not old_str:
            return "OK"
        if "\r\n" in content:
            old_str = old_str.replace("\r\n", "\n").replace("\n", "\r\n")
            new_str = new_str.replace("\r\n", "\n").replace("\n", "\r\n")
        count = content.count(old_str)
        if count == 0 or not replace_all and count != 1:
            raise ValueError(
                "目标文本不存在或匹配不唯一，请增加上下文或使用 replace_all"
            )
        sandbox.write_file(
            path, content.replace(old_str, new_str, -1 if replace_all else 1)
        )
        _marks(runtime).pop((sandbox.id, path), None)
    return "OK"


def glob(
    runtime: ToolRuntime[dict],
    pattern: str,
    path: str = "/mnt/user-data/workspace",
    description: str = "",
    include_dirs: bool = False,
    max_results: int = 200,
) -> str:
    """按文件名模式搜索，例如 **/*.py；返回虚拟路径和是否截断。"""
    if not 1 <= max_results <= 1000:
        raise ValueError("max_results 范围为 1～1000")
    matches, truncated = sandbox_from_runtime(runtime).glob(
        path, pattern, include_dirs=include_dirs, max_results=max_results
    )
    return json.dumps({"paths": matches, "truncated": truncated}, ensure_ascii=False)


def ls(
    runtime: ToolRuntime[dict],
    path: str = "/mnt/user-data/workspace",
    description: str = "",
) -> str:
    """列出目录第一层内容；空目录与读取失败严格区分。"""
    return json.dumps(sandbox_from_runtime(runtime).list_dir(path), ensure_ascii=False)


def _command_result(result):
    """命令接口返回文本，工具检查 JSON 退出码；失败走统一工具错误链。"""
    if isinstance(result, str):
        result = json.loads(result)
    payload = json.dumps(result, ensure_ascii=False)
    if result["exit_code"] != 0 or result["stop_reason"]:
        raise RuntimeError(payload)
    return payload


def bash(runtime: ToolRuntime[dict], command: str, description: str = "") -> str:
    """在所选 Sandbox 执行命令，默认 cwd 为 workspace。本课 Local 模式具有宿主机权限，Windows 用 PowerShell。使用相对路径，不启动后台服务。"""
    return _command_result(sandbox_from_runtime(runtime).execute_command(command))


async def _bash_async(
    runtime: ToolRuntime[dict], command: str, description: str = ""
) -> str:
    # 命令的取消清理由具体实现负责；工具不再知道 subprocess 或宿主机路径。
    # await 先取得完整命令结果，再交给 _command_result 判断退出码；它不会
    # 自动把同步方法变成异步，非阻塞和取消能力由具体 Sandbox 实现提供。
    return _command_result(
        await sandbox_from_runtime(runtime).execute_command_async(command)
    )


def create_filesystem_tools():
    """每个函数的原始签名用于工具 schema；runtime 自动由 ToolNode 隐藏并注入。"""
    tools = []
    for function in (read_file, write_file, str_replace, glob, ls):
        # 工厂捕获当前 function；不能在循环中直接用未绑定的闭包变量。
        def make_async(target):
            async def call(**kwargs):
                # 已开始的文件写入不能被 Python 强杀；取消时排空该次操作，
                # 再向上传播取消，避免 Run 终止后后台写入仍继续。
                # target 是普通 def 文件函数：直接调用会阻塞事件循环。
                # to_thread 在线程池调用它；create_task 使这个协程可调度、
                # 可追踪，kwargs 中框架注入的 runtime 仍传给原函数。
                task = asyncio.create_task(asyncio.to_thread(target, **kwargs))
                try:
                    # 正常等待结果；shield 让外层取消不丢失工作线程的完成状态。
                    return await asyncio.shield(task)
                except asyncio.CancelledError:
                    # 写文件一旦开始，不能把取消当成回滚。先等当前写入收尾，
                    # 再把取消交回上层，防止 Run 已结束而后台还在写。
                    while not task.done():
                        try:
                            await asyncio.shield(task)
                        except asyncio.CancelledError:
                            # 允许重复取消，但不重复启动文件操作或跳过等待。
                            continue
                        except Exception:
                            break
                    if not task.cancelled():
                        # 主动读取异常，避免出现“Task exception was never retrieved”。
                        task.exception()
                    raise

            return call

        tools.append(
            StructuredTool.from_function(function, coroutine=make_async(function))
        )
    tools.append(StructuredTool.from_function(bash, coroutine=_bash_async))
    return tools
