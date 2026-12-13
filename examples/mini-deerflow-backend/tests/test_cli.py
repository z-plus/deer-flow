"""CLI 传工厂，Uvicorn 真正按工厂创建循环；不启动 HTTP 服务或在线模型。"""

import asyncio
import runpy
import sys
from pathlib import Path
from unittest.mock import patch
import pytest
from uvicorn import Config


@pytest.mark.parametrize("reload", [False, True])
def test_cli_starts_gateway(reload):
    cli = runpy.run_path(str(Path(__file__).resolve().parents[1] / "app" / "cli.py"))
    argv = ["mini-deerflow", "--port", "8003"] + (["--reload"] if reload else [])
    with patch("sys.argv", argv):
        with patch("uvicorn.run") as run:
            cli["main"]()
    expected = (
        {"loop": "app.gateway.event_loop:create_event_loop"}
        if sys.platform == "win32"
        else {}
    )
    run.assert_called_once_with(
        "app.gateway.app:app", host="127.0.0.1", port=8003, reload=reload, **expected
    )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows psycopg 兼容约束")
@pytest.mark.parametrize("reload", [False, True])
def test_uvicorn_uses_selector_factory_even_without_reload(reload):
    config = Config(
        "app.gateway.app:app",
        loop="app.gateway.event_loop:create_event_loop",
        reload=reload,
    )
    loop = config.get_loop_factory()()
    try:
        assert isinstance(loop, asyncio.SelectorEventLoop)
    finally:
        loop.close()
