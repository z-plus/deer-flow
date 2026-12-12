"""Mini DeerFlow Web 服务的命令行入口。"""

import argparse
import logging
import asyncio
import sys

import uvicorn


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument("--reload", action="store_true")
    args = parser.parse_args()
    # psycopg 异步连接在 Windows 要求 Selector；必须在 Uvicorn 创建
    # 事件循环之前设置，不能等数据库连接报错后在已运行的循环里切换。
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    # 审计用 INFO 输出结构化 JSON；为应用 logger 配置处理器，避免只有
    # Uvicorn 自身的访问日志可见。部署时可将 stderr 收集到受控日志文件。
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    uvicorn.run(
        "app.gateway.app:app", host=args.host, port=args.port, reload=args.reload
    )


if __name__ == "__main__":
    main()
