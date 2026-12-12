"""统一数据库配置，负责 RunStore 与 LangGraph checkpoint 的后端选择。"""

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class DatabaseConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    backend: Literal["memory", "sqlite", "postgres"] = "memory"
    # 不指定时使用 sandbox.base_dir/database，由加载器解析成绝对路径。
    sqlite_dir: str | None = None
    # 可写 $DATABASE_URL 引用环境中的凭据；repr 不显示连接信息。
    postgres_url: str = Field(default="", repr=False)
    pool_size: int = Field(default=5, ge=1)
    pool_recycle: int = Field(default=300, ge=1)
    command_timeout: float = Field(default=30.0, gt=0)

    @model_validator(mode="after")
    def require_connection(self):
        if self.backend == "postgres" and not self.postgres_url.strip():
            raise ValueError("postgres 后端必须配置 postgres_url，可使用 $DATABASE_URL")
        if self.sqlite_dir is not None and (
            not self.sqlite_dir.strip() or self.sqlite_dir.startswith("file:")
        ):
            raise ValueError("sqlite_dir 必须是目录路径，不能使用 SQLite URI")
        return self

    @property
    def sqlite_path(self) -> Path:
        # 与 DeerFlow 一样，应用表和 checkpoint 表共用文件，各自拥有连接。
        return (
            Path(
                self.sqlite_dir or Path.home() / ".mini-deerflow" / "database"
            ).expanduser()
            / "deerflow.db"
        )
