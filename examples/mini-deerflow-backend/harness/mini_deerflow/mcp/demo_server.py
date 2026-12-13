"""本地 MCP 演示服务：python -m mini_deerflow.mcp.demo_server。

stdio 的 stdout 专供 JSON-RPC 协议，不能 print 调试文字。框架日志走 stderr。
multiply 用于 Agent 实际调用；session_info 用进程内计数演示连接复用与身份隔离。
此服务无需 API Key，也不访问外网。

完整例：Gateway 发现 multiply → 注册 mcp_math_multiply → 模型传 a=6、b=7
→ adapter 通过 MCP 调用下面的 multiply → 服务返回 42 → ToolMessage 返回主图。
这里是独立协议进程中的函数，不是直接把此 Python 函数对象加入主 Agent tools。
"""

import os

from mcp.server.fastmcp import FastMCP

# FastMCP 负责协议初始化、工具发现、参数校验与结果编码；我们声明业务函数。
server = FastMCP("Mini DeerFlow 数学示例")
# 这是“进程内”计数，不是数据库。发现进程退出后计数消失；身份会话进程
# 被复用时计数递增，重建会话后从 0 开始，所以适合观察连接复用。
_calls = 0


@server.tool()
def multiply(a: int, b: int) -> int:
    """计算两个整数的乘积。"""
    # 装饰器把函数注册到 MCP 服务；类型注解形成模型最终看到的参数 schema，
    # docstring 形成工具说明。这里只做计算，不涉及模型调用，也不消耗模型 Token。
    return a * b


@server.tool()
def session_info() -> dict:
    """演示同一身份会话复用：返回进程号与该进程内累计调用次数。"""
    global _calls
    # 同一会话连续调用：pid 相同、calls 依次为 1、2；另一用户的独立会话
    # 使用其他进程并从 calls=1 开始。这里只演示，不把 pid 当作权限身份。
    _calls += 1
    return {"pid": os.getpid(), "calls": _calls}


if __name__ == "__main__":
    # 只有按脚本或 -m 启动才运行协议循环；import 此模块不会启动服务。
    server.run(transport="stdio")
