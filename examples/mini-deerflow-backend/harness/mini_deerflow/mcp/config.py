"""MCP 操作员配置，不接受模型传入命令、地址或身份。

例：math 服务用 stdio 启动 demo_server.py，模型只看见 mcp_math_multiply。
stdio 启动的是宿主机进程，权限与 Gateway 相同；cwd 不是安全沙箱。

例如操作员配置 transport="stdio"、command="python"、
args=["-m", "mini_deerflow.mcp.demo_server"]：本类检查这组字段是否自洽；
client.py 负责转换字段；runtime.py 才会真正连接。仅构造本配置不会启动进程。

此文件只定义“单台服务器”的 MCPServerConfig；整组 MCPConfig（servers、
超时、容量）按当前项目结构放在 mini_deerflow/config.py，与 AppConfig 集成。
"""

from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, model_validator


class MCPServerConfig(BaseModel):
    """config.yaml → mcp.servers.<服务器名> 下的一个服务器配置。"""

    # 未知键立即报错，避免 transport 拼错后悄悄按默认 stdio 启动；strict
    # 禁止把字符串 "false" 当作布尔值。Literal 同时限制支持的传输协议。
    model_config = ConfigDict(extra="forbid", strict=True)
    # 只决定发现时是否跳过；禁用的配置仍必须通过字段校验，便于之后安全启用。
    enabled: bool = True
    # stdio：本机子进程 stdin/stdout；http：Streamable HTTP；sse：旧 SSE 传输。
    transport: Literal["stdio", "http", "sse"] = "stdio"
    # 仅 stdio 使用。这里是可执行程序名/路径，不拼接为 shell 命令字符串。
    command: str | None = None
    # 每项是独立命令参数，例如 ["-m", "mini_deerflow.mcp.demo_server"]。
    # default_factory 确保不同服务器有独立列表，互不污染。
    args: list[str] = Field(default_factory=list)
    # 仅 http/sse 使用；没有凭据插入接口，本课拒绝 URL 内嵌用户名和密码。
    url: str | None = None

    @model_validator(mode="after")
    def check_connection(self):
        """字段解析完成后，校验传输类型与连接字段之间的组合约束。

        例如单独看 command 和 url 都可能是合法字符串，但 stdio 同时填 url
        会产生歧义，所以必须在 model_validator 中联合检查。成功要返回 self。
        """
        # 第一课不提供任意 env/header/cwd 注入。凭据与个人连接后续单独教学。
        if self.transport == "stdio":
            if not self.command or not self.command.strip() or self.url:
                raise ValueError("stdio 需要非空 command，不能设置 url")
        else:
            # urlparse 只拆分地址，不发 HTTP 请求，也不验证远端服务是否可用。
            parsed = urlparse(self.url or "")
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise ValueError("HTTP/SSE 需要 http(s) 地址")
            if parsed.username or parsed.password or parsed.fragment:
                raise ValueError("MCP 地址不能包含用户密码或片段")
            if self.command is not None or self.args:
                # HTTP/SSE 不启动本地进程，防止配置看起来是远端却夹带本机命令。
                raise ValueError("HTTP/SSE 不能设置 command/args")
        return self
