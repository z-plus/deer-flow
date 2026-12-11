"""LocalSandbox 专用的路径边界与 UTF-8 文件 I/O。

对应生产本地路径映射；读后写策略已移到 tools/filesystem.py。
目录由 Provider 根据当前执行身份计算，不直接信任模型或旧 checkpoint。
这是结构化文件 API 的边界；不能限制 bash 子进程访问宿主机。
"""

from pathlib import Path, PurePosixPath

MAX_FILE_BYTES = 1024 * 1024


def resolve_path(runtime, path):
    """只允许三类虚拟目录，先检查路径片段，再检查解析后的真实路径。"""
    if not isinstance(path, str) or "\\" in path or "\x00" in path:
        raise PermissionError("请使用 /mnt/user-data 下的正斜杠虚拟路径")
    virtual = PurePosixPath(path)
    if ".." in virtual.parts or not path.startswith("/mnt/user-data/"):
        raise PermissionError("禁止路径穿越或访问宿主机绝对路径")
    parts = virtual.parts
    if len(parts) < 4 or parts[3] not in {"workspace", "uploads", "outputs"}:
        raise PermissionError("只允许 workspace、uploads、outputs 三类目录")
    # Windows 的冒号可产生盘符或 NTFS 备用数据流，因此尾部也要拒绝。
    if any(":" in part for part in parts[4:]):
        raise PermissionError("文件名不能包含冒号")
    data = runtime.state.get("thread_data") or {}
    configured = data.get(f"{parts[3]}_path")
    if not configured:
        raise RuntimeError("缺少 thread_data，请先接入 ThreadDataMiddleware")
    root = Path(configured).resolve()
    candidate = root.joinpath(*parts[4:]).resolve()
    if not candidate.is_relative_to(root):
        raise PermissionError("解析后的路径超出当前 thread 目录")
    # 对齐 DeerFlow host_paths.windows_incompatible_segment：新路径不能
    # 使用 Windows 设备名或以空格/点结尾；已有真实路径仍可读/改名。
    # 这些名称在 Windows 会被解释为设备或被系统归一化，不能作为普通文件创建。
    if not candidate.exists():
        reserved = {
            "CON",
            "PRN",
            "AUX",
            "NUL",
            *(
                f"{prefix}{digit}"
                for prefix in ("COM", "LPT")
                for digit in "123456789¹²³"
            ),
        }
        for part in parts[4:]:
            if (
                part.endswith((" ", "."))
                or part.split(".", 1)[0].rstrip(" ").upper() in reserved
            ):
                raise PermissionError("新路径含 Windows 保留设备名或尾部空格/点")
    return candidate


def read_text(path):
    """显式 UTF-8，保留原始换行；超大文件拒绝整读，避免内存无界增长。"""
    with path.open("rb") as stream:
        data = stream.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise ValueError("本课只支持不超过 1 MiB 的文本文件")
    return data.decode("utf-8")


def write_text(path, content):
    """父目录按需创建，newline='' 防止 Windows 自动改写 LF 为 CRLF。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as stream:
        stream.write(content)
