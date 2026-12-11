"""操作员配置，启动时读取；模型和客户端请求不能修改执行策略。"""

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class SandboxConfig:
    # local 是内置策略；module:Class 允许可信操作员安装的 Provider 实现。
    # remote 不是实现，选择它会明确报错，不会悄悄在本机执行命令。
    use: str = "local"
    base_dir: Path = Path.home() / ".mini-deerflow"
    max_cached_threads: int = 256
    # 必须显式开启才允许在宿主机执行命令；cwd 和路径校验不是 OS 隔离。
    allow_host_bash: bool = False

    def __post_init__(self):
        if not isinstance(self.use, str) or not self.use.strip():
            raise ValueError("Sandbox use 不能为空")
        if (
            isinstance(self.max_cached_threads, bool)
            or not isinstance(self.max_cached_threads, int)
            or self.max_cached_threads < 1
        ):
            raise ValueError("max_cached_threads 必须是正整数")
        if not isinstance(self.allow_host_bash, bool):
            raise ValueError("allow_host_bash 必须是布尔值")
        object.__setattr__(self, "base_dir", Path(self.base_dir).expanduser().resolve())

    @classmethod
    def from_config(cls):
        """独立调用也读取同一个 YAML，不允许旧环境变量覆盖执行策略。"""
        from mini_deerflow.config import load_config

        return load_config().sandbox_config()
