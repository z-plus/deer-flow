"""本机命令运行：有界捕获、超时及取消后的进程树清理。

参照生产 local/local_sandbox.py。cwd 只是默认目录，不是权限隔离；
本工具适合本地可信教学，不适合作为多租户远程代码执行服务。
"""

import asyncio
import os
import shutil
import signal
import subprocess
import threading
import time


def _kill_tree(process):
    """超时和取消均清理进程树；Windows 使用原生 taskkill。"""
    if os.name == "nt":
        subprocess.run(
            [
                os.path.join(
                    os.environ.get("SystemRoot", r"C:\Windows"),
                    "System32",
                    "taskkill.exe",
                ),
                "/PID",
                str(process.pid),
                "/T",
                "/F",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if process.poll() is None:
        process.kill()
    process.wait(timeout=10)


def execute(command, cwd, cancelled, timeout=30):
    """同步运行核心；每个管道一直排空，但最多保存 25000 字节。

    不能只在结束后截断 communicate() 的结果，否则此前内存仍可能耗尽。
    命令没有交互 stdin，每次启动新 Shell，不保留 cd 或环境变量修改。
    """
    if os.name == "nt":
        shell = shutil.which("pwsh") or shutil.which("powershell")
        if not shell:
            raise RuntimeError("Windows 需要 PowerShell")
        args = [
            shell,
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "$OutputEncoding=[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new(); "
            + command,
        ]
    else:
        shell = shutil.which("bash")
        if not shell:
            raise RuntimeError("需要安装 bash")
        args = [shell, "-c", command]
    # 不把 Gateway API Key、Token 等整个继承给子进程。保留启动系统工具
    # 必需的基础环境；本课不提供额外凭证注入和输出密钥脱敏能力。
    allowed = {
        "path",
        "pathext",
        "systemroot",
        "windir",
        "comspec",
        "home",
        "userprofile",
        "temp",
        "tmp",
        "lang",
        "lc_all",
    }
    env = {key: value for key, value in os.environ.items() if key.lower() in allowed}
    if cancelled.is_set():
        raise RuntimeError("命令已取消，未启动")
    process = subprocess.Popen(
        args,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=os.name != "nt",
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
    )
    captures = []
    threads = []

    def drain(pipe, capture):
        try:
            while data := pipe.read(4096):
                capture.extend(data[: max(0, 25000 - len(capture))])
        finally:
            pipe.close()

    for pipe in (process.stdout, process.stderr):
        capture = bytearray()
        captures.append(capture)
        worker = threading.Thread(target=drain, args=(pipe, capture), daemon=True)
        worker.start()
        threads.append(worker)
    deadline = time.monotonic() + timeout
    reason = None
    try:
        while process.poll() is None:
            if cancelled.wait(0.05):
                reason = "cancelled"
                break
            if time.monotonic() >= deadline:
                reason = "timed_out"
                break
    finally:
        # 即使前台退出，后台派生进程仍可能持有管道。教学命令不允许后台
        # 守护任务跨调用存活；POSIX 在退出后也清理剩余进程组。
        if reason or os.name != "nt":
            _kill_tree(process)
        for worker in threads:
            worker.join(timeout=2)
    return {
        "stdout": captures[0].decode("utf-8", errors="replace"),
        "stderr": captures[1].decode("utf-8", errors="replace"),
        "exit_code": process.returncode,
        "stop_reason": reason,
        "capture_limit_bytes": 25000,
    }


async def execute_async(command, cwd, timeout=30):
    """取消时先通知工作线程、等清理完成，再把取消传播回 RunManager。"""
    # threading.Event 是事件循环与工作线程之间的通知旗标，不是 asyncio.Event。
    # 工作线程执行同步 execute，它定期检查此旗标并负责杀掉命令进程树。
    cancelled = threading.Event()
    # create_task 调度 to_thread 返回的协程；真正阻塞的进程等待在工作线程，
    # HTTP/SSE 所在事件循环不被同步等待卡住。保存 task 以便取消后等它清理。
    task = asyncio.create_task(
        asyncio.to_thread(execute, command, cwd, cancelled, timeout)
    )
    try:
        # shield 只防止外层取消连带取消 task；当前协程依然会收到取消异常。
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # asyncio 无法强杀线程，通过旗标让 execute 协作终止子进程。
        cancelled.set()
        while not task.done():
            try:
                # 等待线程完成进程清理。等待期间让出事件循环，不是忙循环。
                await asyncio.shield(task)
            except asyncio.CancelledError:
                # 再次取消不能让清理提前退出；仍然等待原来的那一个任务。
                continue
            except Exception:
                break
        # 取出异常避免后台任务无人消费；不以工作线程异常替代原取消。
        if not task.cancelled():
            task.exception()
        # 用户取消仍向上传播；不能返回一个普通字符串假装命令成功。
        raise
