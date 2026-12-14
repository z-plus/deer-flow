"""Teacher 的统一操作员配置：文件缓存 → YAML 校验 → 每 Run 快照。

对应 DeerFlow config/app_config.py 的职责，保留本课已经实现的配置项。
不从环境变量补充策略，避免 YAML 看起来关闭、实际被旧环境变量开启。
"""

from pathlib import Path
from threading import RLock
import os

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from mini_deerflow.sandbox.config import SandboxConfig
from mini_deerflow.persistence.config import DatabaseConfig
from mini_deerflow.mcp.config import MCPConfig
from mini_deerflow.auth_config import AuthConfig
from mini_deerflow.memory.config import MemoryConfig


class Settings(BaseModel):
    # 禁止未知字段与隐式类型转换：例如 "false" 字符串不能冒充布尔开关。
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class LLMErrorConfig(Settings):
    max_attempts: int = Field(default=3, ge=1)
    base_delay_seconds: float = Field(default=0.25, ge=0)


class LoopDetectionConfig(Settings):
    warn_threshold: int = Field(default=3, ge=1)
    hard_limit: int = Field(default=5, ge=1)
    window_size: int = Field(default=20, ge=1)

    @model_validator(mode="after")
    def check_order(self):
        if not self.warn_threshold < self.hard_limit <= self.window_size:
            raise ValueError("要求 warn_threshold < hard_limit <= window_size")
        return self


class TokenBudgetConfig(Settings):
    max_tokens: int = Field(default=100000, ge=1)
    warn_threshold: float = Field(default=0.8, gt=0, le=1)
    hard_stop_threshold: float = Field(default=1.0, gt=0, le=1)

    @model_validator(mode="after")
    def check_order(self):
        if self.warn_threshold >= self.hard_stop_threshold:
            raise ValueError("warn_threshold 必须小于 hard_stop_threshold")
        return self


class SummarizationConfig(Settings):
    trigger_tokens: int = Field(default=12000, ge=1)
    keep_messages: int = Field(default=8, ge=1)


class ModelConfig(Settings):
    provider: str = Field(default="openai", min_length=1)
    model: str = Field(default="gpt-4.1-mini", min_length=1)


class SandboxSettings(Settings):
    use: str = Field(default="local", min_length=1)
    base_dir: str = "~/.mini-deerflow"
    max_cached_threads: int = Field(default=256, ge=1)
    allow_host_bash: bool = False


class SkillsConfig(Settings):
    # 可信操作员维护的 public 技能；默认演示目录与 cwd 无关。
    root: str = str(Path(__file__).resolve().parents[2] / "skills" / "public")
    enabled: list[str] = Field(default_factory=lambda: ["study-notes"])


class SubagentsConfig(Settings):
    # 服务端普通委派策略；业务轮数由 after_model 计数，绝不冒充图 superstep。
    enabled: bool = True
    timeout_seconds: float = Field(default=120.0, gt=0)
    max_turns: int = Field(default=12, ge=1)
    max_concurrent: int = Field(default=2, ge=1, le=8)
    max_total_per_run: int = Field(default=4, ge=1)
    event_poll_interval: float = Field(default=0.1, gt=0, le=5)
    step_max_chars: int = Field(default=8192, ge=1)


class AppConfig(Settings):
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    auth: AuthConfig = Field(default_factory=AuthConfig)
    mcp: MCPConfig = Field(default_factory=MCPConfig)
    subagents: SubagentsConfig = Field(default_factory=SubagentsConfig)
    skills: SkillsConfig = Field(default_factory=SkillsConfig)
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    model: ModelConfig = Field(default_factory=ModelConfig)
    sandbox: SandboxSettings = Field(default_factory=SandboxSettings)
    llm_error_handling: LLMErrorConfig = Field(default_factory=LLMErrorConfig)
    loop_detection: LoopDetectionConfig = Field(default_factory=LoopDetectionConfig)
    token_budget: TokenBudgetConfig = Field(default_factory=TokenBudgetConfig)
    summarization: SummarizationConfig = Field(default_factory=SummarizationConfig)

    def sandbox_config(self):
        # 转成 Provider 已有的不可变配置。~ 按当前操作系统用户展开；
        # 相对目录在 load_config 中转为相对配置文件位置，不依赖启动 cwd。
        return SandboxConfig(**self.sandbox.model_dump())


# config.py 位于 harness/mini_deerflow 下；默认固定寻找 Teacher 根目录。
DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config.yaml"

# 按规范化绝对路径区分文件。锁覆盖比较、读取、校验、提交，防止两个
# 请求同时重载时，较旧的读取结果覆盖较新的缓存。
_cache: dict[Path, tuple[tuple[int, int, int], AppConfig]] = {}
_cache_lock = RLock()


def _signature(stat):
    # 使用“不相等”判断，而非 >：备份恢复可能让 mtime 倒退。
    return stat.st_mtime_ns, stat.st_size, stat.st_ino


def load_config(path: str | Path | None = None) -> AppConfig:
    """按文件元数据缓存；修改后下一次读取时重新加载。

    文件缺失或格式错误直接报错，不能静默退回默认值掩盖部署错误。
    safe_load 不允许 YAML 构造 Python 对象；配置仍只应由可信操作员编辑。
    """
    source = (Path(path) if path is not None else DEFAULT_CONFIG_PATH).resolve()
    with _cache_lock:
        signature = _signature(source.stat())
        cached = _cache.get(source)
        if cached is not None and cached[0] == signature:
            # 返回深拷贝：调用者修改参数不会污染缓存或其他 Run 的快照。
            return cached[1].model_copy(deep=True)
        for _ in range(3):
            with source.open(encoding="utf-8-sig") as stream:
                before = _signature(os.fstat(stream.fileno()))
                content = stream.read()
                after = _signature(os.fstat(stream.fileno()))
            if before == after == _signature(source.stat()):
                break
            # 保存期间发生写入/原子替换：重新读，不把旧内容登记成新版本。
        else:
            raise RuntimeError("配置文件持续变化，请保存完成后重试")
        raw = yaml.safe_load(content)
        if not isinstance(raw, dict):
            raise ValueError("config.yaml 顶层必须是对象")
        config = AppConfig.model_validate(raw)
        config.skills.root = str(
            (source.parent / Path(config.skills.root).expanduser()).resolve()
        )
        root = Path(config.sandbox.base_dir).expanduser()
        config.sandbox.base_dir = str((source.parent / root).resolve())
        if config.memory.backend_config.storage_path:
            config.memory.backend_config.storage_path = str(
                (
                    source.parent
                    / Path(config.memory.backend_config.storage_path).expanduser()
                ).resolve()
            )
        db_root = (
            Path(config.database.sqlite_dir).expanduser()
            if config.database.sqlite_dir is not None
            else Path(config.sandbox.base_dir) / "database"
        )
        config.database.sqlite_dir = str((source.parent / db_root).resolve())
        # 只有完整解析并验证成功才能更新缓存；错误文件仍明确抛出，
        # 不把半写入或非法配置当作有效配置，也不静默继续使用旧策略。
        _cache[source] = (after, config)
        return config.model_copy(deep=True)
