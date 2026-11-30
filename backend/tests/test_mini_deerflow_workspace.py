from __future__ import annotations

import tomllib
from pathlib import Path


BACKEND_ROOT = Path(__file__).parents[1]
REPOSITORY_ROOT = BACKEND_ROOT.parent


def test_mini_deerflow_uses_backend_uv_workspace() -> None:
    backend_config = tomllib.loads((BACKEND_ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    assert "../examples/mini-deerflow-backend" in backend_config["tool"]["uv"]["workspace"]["members"]
    assert "mini-deerflow-backend" in backend_config["dependency-groups"]["dev"]
    assert backend_config["tool"]["uv"]["sources"]["mini-deerflow-backend"] == {"workspace": True}
    assert not (REPOSITORY_ROOT / "examples" / "mini-deerflow-backend" / "uv.lock").exists()
