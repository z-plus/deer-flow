"""校验生产算法一致；归一化用户授权的宿主路径适配和接口入口重定向。"""

import ast
import hashlib
import json
from pathlib import Path
from scripts.sync_deermem import adapt_layout


def test_native_snapshot_matches_production_ast_and_resources():
    project = Path(__file__).resolve().parents[1]
    repo = project.parents[1]
    vendor = project / "harness/mini_deerflow/memory/vendor"
    manifest = json.loads((vendor / "SOURCE.json").read_text(encoding="utf-8"))
    assert len(manifest["files"]) == 28
    assert manifest["host_path_layout"] == "users/{identity_key(user_id)}/memory"
    for source_path, digest in manifest["files"].items():
        source = repo / source_path
        assert hashlib.sha256(source.read_bytes()).hexdigest() == digest
        if source.name == "manager.py":
            # 公共类与字段/能力校验原样提取，不把宿主的全局工厂复制进来。
            tree = ast.parse(source.read_text(encoding="utf-8-sig"))
            target = ast.parse((vendor / "contract.py").read_text(encoding="utf-8"))
            expected = {
                n.name: ast.dump(n)
                for n in tree.body
                if isinstance(n, ast.ClassDef) and n.name != "LangfuseMemoryCallbacks"
            }
            actual = {
                n.name: ast.dump(n) for n in target.body if isinstance(n, ast.ClassDef)
            }
            assert expected == actual
            continue
        relative = source.relative_to(
            repo / "backend/packages/harness/deerflow/agents/memory/backends/deermem"
        )
        target = vendor / relative
        raw = adapt_layout(source.read_text(encoding="utf-8-sig"), source.name)
        if source.name == "deer_mem.py":
            raw = raw.replace(
                "from deerflow.agents.memory.manager import", "from .contract import"
            )
        current = target.read_text(encoding="utf-8")
        if target.suffix == ".py":
            assert ast.dump(ast.parse(raw)) == ast.dump(ast.parse(current)), relative
        else:
            assert raw == current, relative
