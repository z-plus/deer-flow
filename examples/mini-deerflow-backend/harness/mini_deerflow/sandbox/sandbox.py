"""Sandbox 公共契约：工具依赖能力，不依赖宿主机文件路径。

对应生产 sandbox/sandbox.py。本课只纳入已有六个工具使用的操作，
download/update_file、grep、持久 Shell scope 和凭证注入留待对应课程。
以后接远程 Provider 时，应实现这些方法，而不是修改模型工具的业务代码。
"""

from abc import ABC, abstractmethod
from threading import RLock


class Sandbox(ABC):
    """一个已经获取的执行环境；id 是服务端标识，不是授权凭证。"""

    persistent_shell_sessions: bool | None = None

    def __init__(self, id: str):
        self.id = id
        # 读后写保护跨“读取、校验、写入”多个接口，必须在同一锁内完成。
        # 每实例一把锁，避免所有用户的文件操作挤在全局锁上。
        # 这是进程内保护，远程跨进程版本控制需具体后端自行实现。
        self.file_lock = RLock()

    @abstractmethod
    def read_file(
        self, path: str, start_line: int | None = None, end_line: int | None = None
    ) -> str:
        """读取虚拟路径的 UTF-8 文本；缺失必须抛 FileNotFoundError。"""

    @abstractmethod
    def write_file(self, path: str, content: str, append: bool = False) -> None:
        """创建、覆盖或追加；方法内部负责自身的路径映射和 I/O。"""

    @abstractmethod
    def list_dir(self, path: str, max_depth: int = 1) -> list[str]:
        """返回虚拟路径；空目录可返回 []，失败不能伪装成空目录。"""

    @abstractmethod
    def glob(
        self,
        path: str,
        pattern: str,
        *,
        include_dirs: bool = False,
        max_results: int = 200,
    ) -> tuple[list[str], bool]:
        """返回路径及是否截断；调用者无需了解本机或远程搜索实现。"""

    @abstractmethod
    def execute_command(self, command: str, timeout: float | None = None) -> str:
        """返回命令结果文本；本课统一采用 JSON 结果文本，非零状态由工具识别。"""

    @abstractmethod
    async def execute_command_async(
        self, command: str, timeout: float | None = None
    ) -> str:
        """异步执行必须保留取消清理契约，不能仅后台发起后丢弃任务。"""
