"""参照 DeerFlow mcp/client.py：把已校验配置转换为 adapter 连接参数。

此处只转换数据，不创建连接或启动子进程。实际资源所有权归 MCPRuntime。
"""


def build_server_params(settings):
    if settings.transport == "stdio":
        return {
            "transport": "stdio",
            "command": settings.command,
            "args": list(settings.args),
        }
    return {"transport": settings.transport, "url": settings.url}
