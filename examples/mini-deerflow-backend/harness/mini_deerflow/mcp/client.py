"""参照 DeerFlow mcp/client.py：把已校验配置转换为 adapter 连接参数。

此处只转换数据，不创建连接或启动子进程。实际资源所有权归 MCPRuntime。

例：MCPServerConfig(command="python", args=["-m", "mini_deerflow.mcp.demo_server"])
    → {"transport": "stdio", "command": "python", "args": [...]}。
HTTP 配置则得到 {"transport": "http", "url": "http://127.0.0.1:8002/mcp"}。
服务器名由 runtime.py 放在外层字典键里，格式为 {server_name: 本函数返回值}。
"""


def build_server_params(settings):
    """settings 是已校验的单台 MCPServerConfig，返回 adapter 需要的普通字典。"""
    if settings.transport == "stdio":
        return {
            # SDK 按 transport 选择连接实现，command/args 交给子进程 API，
            # 不经过 PowerShell 或 bash 拼接执行。
            "transport": "stdio",
            "command": settings.command,
            "args": list(settings.args),  # 复制列表，不让下游修改配置中的原列表。
        }
    # 配置模型已确保只有 http/sse 会来到这里，并已检查 url 基本格式。
    return {"transport": settings.transport, "url": settings.url}
