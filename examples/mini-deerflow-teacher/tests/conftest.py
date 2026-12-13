from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def example_config(monkeypatch, tmp_path):
    """测试使用可提交模板，不能依赖开发者被 Git 忽略的本地 config.yaml。"""
    import mini_deerflow.config as config

    monkeypatch.setattr(
        config,
        "DEFAULT_CONFIG_PATH",
        Path(__file__).resolve().parents[1] / "config.example.yaml",
    )
    # 生命周期检查不读写开发者真实 JWT 密钥；测试自己的文件仍真实生成/复用。
    from importlib import import_module
    from app.auth.service import load_secret

    gateway = import_module("app.gateway.app")
    monkeypatch.setattr(
        gateway, "load_secret", lambda _: load_secret(tmp_path / "jwt_secret")
    )


@dataclass
class FakeModel:
    """无需凭据的脚本化模型，用于编写结果确定的测试。"""

    responses: deque[Any] = field(default_factory=deque)
    requests: list[Any] = field(default_factory=list)

    def invoke(self, messages: Any) -> Any:
        self.requests.append(messages)
        if not self.responses:
            raise AssertionError("FakeModel has no scripted response")
        return self.responses.popleft()


@pytest.fixture
def fake_model() -> FakeModel:
    return FakeModel()
