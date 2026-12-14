"""记忆和 workspace 复用同一用户映射；覆盖全量索引与旧路径迁移。"""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from mini_deerflow.sandbox.workspace import ThreadDataMiddleware, identity_key
from mini_deerflow.memory.layout_migration import migrate_layout
from mini_deerflow.memory.vendor.deermem.core.storage import (
    _render_fact_markdown,
    create_empty_memory,
)
from mini_deerflow.memory.vendor.deermem.core.paths import (
    safe_user_id,
    memory_file_path,
)
from test_long_term_memory import service


@pytest.mark.parametrize(
    "user_id", ["local-user", "9ba4bb1f-5708-4226-bec3-fa80a4b1258e", "some:user"]
)
def test_memory_belongs_to_existing_user_directory(tmp_path, user_id):
    manager = service(tmp_path)
    try:
        workspace = ThreadDataMiddleware(tmp_path).before_agent(
            {}, SimpleNamespace(context={"user_id": user_id, "thread_id": "t"})
        )["thread_data"]["workspace_path"]
        manager.create_fact(user_id, "asyncio preference", confidence=0.9)
        path = memory_file_path(manager.backend._config, user_id=user_id)
        assert (
            path
            == tmp_path / "users" / identity_key(user_id) / "memory" / "memory.json"
        )
        assert Path(workspace).is_relative_to(path.parent.parent)
        assert not (tmp_path / "users" / safe_user_id(user_id)).exists()
        assert manager.rebuild_index()
        assert manager.search("asyncio", user_id=user_id)
    finally:
        manager.close()


def old_native(root, user_id):
    directory = root / "users" / safe_user_id(user_id)
    directory.mkdir(parents=True)
    manifest = create_empty_memory()
    manifest.pop("facts")
    manifest["version"] = "2.0"
    manifest["revision"] = 1
    (directory / "memory.json").write_text(json.dumps(manifest), encoding="utf-8")
    fact = {
        "id": "fact_old",
        "content": "asyncio old preference",
        "category": "preference",
        "confidence": 0.9,
        "revision": 1,
        "createdAt": "2026-01-01T00:00:00Z",
        "scope": {"userId": user_id, "agentName": "__default__"},
        "source": {"type": "manual", "threadId": None},
    }
    # 生产事实分片规则与路径无关；用真实 helper 得到旧布局下的分片。
    from mini_deerflow.memory.vendor.deermem.core.paths import fact_file_path

    target = fact_file_path(
        directory / "memory.json", "fact_old", agent_name="__default__"
    )
    target.parent.mkdir(parents=True)
    target.write_bytes(_render_fact_markdown(fact))
    return directory


def test_old_layout_migration_is_verified_and_rebuildable(tmp_path):
    old = old_native(tmp_path, "local-user")
    other = tmp_path / "users" / identity_key("local-user") / "threads" / "existing.txt"
    other.parent.mkdir(parents=True)
    other.write_text("keep", encoding="utf-8")
    assert migrate_layout(tmp_path, "local-user")["status"] == "planned"
    assert old.exists()
    with pytest.raises(ValueError, match="迁移"):
        service(tmp_path)
    assert migrate_layout(tmp_path, "local-user", apply=True)["status"] == "migrated"
    assert not old.exists()
    assert other.read_text(encoding="utf-8") == "keep"
    assert list((tmp_path / "memory-layout-backups").rglob("*.zip"))
    assert (
        migrate_layout(tmp_path, "local-user", apply=True)["status"]
        == "already_migrated"
    )
    manager = service(tmp_path)
    try:
        assert manager.rebuild_index()
        assert manager.search("asyncio", user_id="local-user")[0]["id"] == "fact_old"
    finally:
        manager.close()


def test_full_rebuild_does_not_index_workspace_or_backup_markdown(tmp_path):
    manager = service(tmp_path)
    try:
        manager.create_fact("u", "canonical asyncio", confidence=0.9)
        fact = manager.get_memory("u")["facts"][0]
        fact["id"], fact["content"] = "fact_untrusted", "forgedkeyword"
        for directory in (
            tmp_path / "users" / identity_key("u") / "threads" / "t",
            tmp_path / "memory-layout-backups",
        ):
            path = (
                directory
                / "agents"
                / "__default__"
                / "facts"
                / "xx"
                / "fact_untrusted.md"
            )
            path.parent.mkdir(parents=True)
            path.write_bytes(_render_fact_markdown(fact))
        assert manager.rebuild_index()
        assert not manager.search("forgedkeyword", user_id="u")
        assert manager.search("asyncio", user_id="u")
    finally:
        manager.close()


def test_corrupt_manifest_does_not_prevent_other_users_starting(tmp_path):
    from mini_deerflow.memory.vendor.contract import MemoryCorruptionError

    broken = tmp_path / "users" / identity_key("broken") / "memory" / "memory.json"
    broken.parent.mkdir(parents=True)
    broken.write_text("invalid-json", encoding="utf-8")
    manager = service(tmp_path)
    try:
        with pytest.raises(MemoryCorruptionError):
            manager.get_memory("broken")
        manager.create_fact("healthy", "asyncio preference", confidence=0.9)
        assert manager.search("asyncio", user_id="healthy")
        assert broken.read_text(encoding="utf-8") == "invalid-json"
    finally:
        manager.close()


def test_migration_refuses_different_target_and_preserves_source(tmp_path):
    source = old_native(tmp_path, "u")
    target = tmp_path / "users" / identity_key("u") / "memory"
    target.mkdir(parents=True)
    (target / "memory.json").write_text(
        '{"version":"2.0","revision":99}', encoding="utf-8"
    )
    with pytest.raises(ValueError, match="不同"):
        migrate_layout(tmp_path, "u", apply=True)
    assert (source / "memory.json").exists()
    assert (
        json.loads((target / "memory.json").read_text(encoding="utf-8"))["revision"]
        == 99
    )
