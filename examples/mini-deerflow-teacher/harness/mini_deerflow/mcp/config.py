"""MCP 操作员配置，不接受模型传入命令、地址或身份。

例：math 服务用 stdio 启动 demo_server.py，模型只看见 mcp_math_multiply。
stdio 启动的是宿主机进程，权限与 Gateway 相同；cwd 不是安全沙箱。
"""

from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, model_validator


class MCPServerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool = True
    transport: Literal["stdio", "http", "sse"] = "stdio"
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    url: str | None = None

    @model_validator(mode="after")
    def check_connection(self):
        # 第一课不提供任意 env/header/cwd 注入。凭据与个人连接后续单独教学。
        if self.transport == "stdio":
            if not self.command or not self.command.strip() or self.url:
                raise ValueError("stdio 需要非空 command，不能设置 url")
        else:
            parsed = urlparse(self.url or "")
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise ValueError("HTTP/SSE 需要 http(s) 地址")
            if parsed.username or parsed.password or parsed.fragment:
                raise ValueError("MCP 地址不能包含用户密码或片段")
            if self.command is not None or self.args:
                raise ValueError("HTTP/SSE 不能设置 command/args")
        return self


class MCPConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    servers: dict[str, MCPServerConfig] = Field(
        default_factory=dict
    )  # 键是操作员指定的服务器名。
    init_timeout_seconds: float = Field(
        default=15.0, gt=0
    )  # 发现/首次会话初始化的等待上限。
    call_timeout_seconds: float = Field(
        default=60.0, gt=0
    )  # 协议工具调用上限，不是 LLM 超时。
    max_sessions: int = Field(
        default=64, ge=1
    )  # 已初始化和初始化中的身份会话共同计数。
