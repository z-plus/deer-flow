from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any

import pytest


@dataclass
class FakeModel:
    """Credential-free scripted model shared by later learning stages."""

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


@pytest.fixture(autouse=True)
def isolated_auth_secret(monkeypatch, tmp_path):
    """生命周期验证使用测试密钥文件，不接触开发者真实 JWT 密钥。"""
    from importlib import import_module
    from app.auth.service import load_secret

    gateway = import_module("app.gateway.app")
    monkeypatch.setattr(
        gateway, "load_secret", lambda _: load_secret(tmp_path / "jwt_secret")
    )
