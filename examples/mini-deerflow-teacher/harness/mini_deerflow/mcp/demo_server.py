"""本地 MCP 演示服务：python -m mini_deerflow.mcp.demo_server。

stdio 的 stdout 专供 JSON-RPC 协议，不能 print 调试文字。框架日志走 stderr。
multiply 用于 Agent 实际调用；session_info 用进程内计数演示连接复用与身份隔离。
此服务无需 API Key，也不访问外网。
"""

import os

from mcp.server.fastmcp import FastMCP

server = FastMCP("Mini DeerFlow 数学示例")
_calls = 0


@server.tool()
def multiply(a: int, b: int) -> int:
    """计算两个整数的乘积。"""
    return a * b


@server.tool()
def session_info() -> dict:
    """演示同一身份会话复用：返回进程号与该进程内累计调用次数。"""
    global _calls
    _calls += 1
    return {"pid": os.getpid(), "calls": _calls}


if __name__ == "__main__":
    server.run(transport="stdio")
