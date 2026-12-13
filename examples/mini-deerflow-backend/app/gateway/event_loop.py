"""显式创建 Gateway 循环，避免 Uvicorn 的 loop_factory 绕过默认 policy。

Windows 例：不论 --reload 是否开启，Gateway 都用 Selector 兼容 psycopg；
stdio MCP 检测到 Selector 后自行启动 Proactor 线程。两者各管自己的资源。
此函数被 Uvicorn 在创建循环时调用，不在 import 时启动循环，也不修改全局策略。
"""

import asyncio
import sys


def create_event_loop():
    """返回新建且尚未运行的循环；运行和关闭由 Uvicorn 的 Runner 负责。"""
    if sys.platform == "win32":
        return asyncio.SelectorEventLoop()
    return asyncio.new_event_loop()
