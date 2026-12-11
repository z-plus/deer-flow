"""LocalSandbox 负责真实文件系统和命令执行，工具层不再调用 pathlib。"""

import json
import threading
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

from ..sandbox import Sandbox
from .. import files, commands
from ..command_paths import prepare_local_command


class LocalSandbox(Sandbox):
    persistent_shell_sessions = False

    def __init__(self, id: str, thread_data: dict[str, str], *, allow_host_bash=False):
        super().__init__(id)
        # thread_data 由 Provider 根据已验证身份计算，不能由工具参数指定。
        self.thread_data = dict(thread_data)
        self.allow_host_bash = allow_host_bash
        # 固定获取时的真实根，后续即使根目录本身被替换成外部链接也不能
        # 把新的链接目标重新当作合法根。仍无法对抗任意宿主机级 TOCTOU。
        self._roots = {name: Path(path).resolve() for name, path in thread_data.items()}

    def _path(self, path):
        # 复用上一课已验证的本地路径解析；该函数只在 LocalSandbox 内使用。
        candidate = files.resolve_path(
            SimpleNamespace(state={"thread_data": self.thread_data}), path
        )
        category = PurePosixPath(path).parts[3]
        if not candidate.is_relative_to(self._roots[f"{category}_path"]):
            raise PermissionError("工作目录根已改变或路径越界")
        return candidate

    def read_file(self, path, start_line=None, end_line=None):
        if (
            start_line is not None
            and start_line < 1
            or end_line is not None
            and end_line < (start_line or 1)
        ):
            raise ValueError("行范围不合法")
        content = files.read_text(self._path(path))
        return (
            "\n".join(content.splitlines()[(start_line or 1) - 1 : end_line])
            if start_line is not None or end_line is not None
            else content
        )

    def write_file(self, path, content, append=False):
        target = self._path(path)
        if append:
            try:
                content = files.read_text(target) + content
            except FileNotFoundError:
                pass
        if len(content.encode("utf-8")) > files.MAX_FILE_BYTES:
            raise ValueError("本课文件最大 1 MiB")
        files.write_text(target, content)

    def glob(self, path, pattern, *, include_dirs=False, max_results=200):
        if (
            PurePosixPath(pattern).is_absolute()
            or ".." in PurePosixPath(pattern).parts
            or "\\" in pattern
            or ":" in pattern
        ):
            raise ValueError("pattern 必须是相对模式，不能包含 .. 或盘符")
        if not 1 <= max_results <= 1000:
            raise ValueError("max_results 范围为 1～1000")
        root = self._path(path)
        if not root.is_dir():
            raise NotADirectoryError("搜索根目录不存在或不是目录")
        matches = []
        for candidate in root.glob(pattern):
            if candidate.is_symlink() or not candidate.resolve().is_relative_to(root):
                continue
            if candidate.is_file() or include_dirs and candidate.is_dir():
                matches.append(
                    path.rstrip("/") + "/" + candidate.relative_to(root).as_posix()
                )
                if len(matches) > max_results:
                    break
        return sorted(matches[:max_results]), len(matches) > max_results

    def list_dir(self, path, max_depth=1):
        if max_depth != 1:
            raise ValueError("本课 list_dir 只实现一层目录")
        # ls 独立于 glob 的结果上限，不能将搜索截断误报为空或完整目录。
        root = self._path(path)
        entries = []
        for candidate in root.iterdir():
            if not candidate.is_symlink() and candidate.resolve().is_relative_to(root):
                entries.append(
                    path.rstrip("/")
                    + "/"
                    + candidate.name
                    + ("/" if candidate.is_dir() else "")
                )
                if len(entries) > 1000:
                    raise ValueError("目录超过 1000 项，请使用带过滤模式的 glob")
        return sorted(entries)

    def _prepare_command(self, command):
        # 开关放在实际执行边界，直接调用 Sandbox 也不能绕过；远程 Provider
        # 不受这个“宿主机”开关限制。默认不启动任何子进程。
        if self.allow_host_bash is not True:
            raise PermissionError(
                "宿主机 bash 默认关闭。仅可信任务可由操作员在 config.yaml 设置 sandbox.allow_host_bash: true；不可信命令应使用隔离 Provider。"
            )
        return prepare_local_command(command, self._path)

    def execute_command(self, command, timeout=None):
        command = self._prepare_command(command)
        return json.dumps(
            commands.execute(
                command,
                self._path("/mnt/user-data/workspace"),
                threading.Event(),
                timeout=30 if timeout is None else timeout,
            ),
            ensure_ascii=False,
        )

    async def execute_command_async(self, command, timeout=None):
        command = self._prepare_command(command)
        # 这里只委托异步执行器，不直接 await 同步 execute_command。
        # 执行器在线程等待进程，并负责收到取消后的进程树清理。
        return json.dumps(
            await commands.execute_async(
                command,
                self._path("/mnt/user-data/workspace"),
                timeout=30 if timeout is None else timeout,
            ),
            ensure_ascii=False,
        )
