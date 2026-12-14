"""上一版教学单文件 → 当前生产 DeerMem 格式的显式迁移。

必须停服后由操作员执行；默认 dry-run。先校验所有旧内容、写并验证备份，
再让生产 import_memory 提交；核对事实和摘要后才改名旧文件。绝不猜哈希对应
哪个账号，调用方必须提供真实 user_id。不改用户权限，也不读取真实 JWT 密钥。
"""

from hashlib import sha256
import json
from pathlib import Path

from mini_deerflow.sandbox.workspace import identity_key
from .vendor.deer_mem import DeerMem
from .vendor.deermem.core.storage import create_empty_memory


def migrate_user(root, user_id, *, apply=False, storage_path=None):
    """迁移一个明确用户，返回计划/结果；冲突保留源文件，不覆盖已存在的新记忆。

    确定性 fact ID 让“已提交、尚未改名”崩溃窗口可重试。已存在的新文件必须
    与迁移计划完全对应，否则拒绝，不能用旧快照覆盖后续编辑。
    """
    root = Path(root).expanduser().resolve()
    source = root / "users" / identity_key(user_id) / "memory" / "memory.json"
    archived = source.with_name("memory.teacher-v1.migrated.json")
    for candidate in (source, archived, source.with_name("memory.teacher-v1.bak")):
        if (
            candidate.is_symlink()
            or candidate.is_junction()
            or not candidate.resolve().is_relative_to(root)
        ):
            raise ValueError("旧教学迁移拒绝链接或越界路径")
    if not source.exists() and not archived.exists():
        return {"status": "missing"}
    using_archive = not source.exists()
    raw = archived.read_bytes() if using_archive else source.read_bytes()
    old = json.loads(raw.decode("utf-8-sig"))
    if isinstance(old, dict) and old.get("version") == "2.0" and archived.exists():
        raw = archived.read_bytes()
        old = json.loads(raw.decode("utf-8-sig"))
        using_archive = True
    if (
        not isinstance(old, dict)
        or old.get("version") != 1
        or not isinstance(old.get("summary"), str)
        or not isinstance(old.get("facts"), list)
        or any(not isinstance(f, str) or not f.strip() for f in old["facts"])
    ):
        raise ValueError("旧教学文件格式不合法，未进行迁移")
    plan = create_empty_memory()
    plan["user"]["personalContext"]["summary"] = old["summary"]
    plan["facts"] = [
        {
            "id": "fact_legacy_" + sha256(f"{index}:{fact}".encode()).hexdigest()[:16],
            "content": fact,
            "category": "context",
            "confidence": 0.5,
            "source": "teacher-v1-migration",
        }
        for index, fact in enumerate(old["facts"])
    ]
    if not apply:
        return {
            "status": "planned",
            "facts": len(plan["facts"]),
            "source_sha256": sha256(raw).hexdigest(),
        }
    backup = source.with_name("memory.teacher-v1.bak")
    if backup.exists():
        if backup.read_bytes() != raw:
            raise ValueError("旧文件与备份不匹配，停止迁移")
    else:
        with backup.open("xb") as stream:
            stream.write(raw)
    if backup.read_bytes() != raw:
        raise ValueError("备份校验失败，停止迁移")
    user = user_id
    target_root = Path(storage_path or root).resolve()
    target = target_root / "users" / identity_key(user_id) / "memory" / "memory.json"
    if (
        target.is_symlink()
        or target.is_junction()
        or not target.resolve().is_relative_to(target_root)
    ):
        raise ValueError("迁移目标路径越界或为链接")
    in_place = target == source
    # 新布局与第一版教学布局目录相同、格式不同。先把已验证备份的旧文件
    # 归档，再让生产导入创建新 manifest，避免生产误读旧字符串事实列表。
    if in_place and not using_archive:
        if archived.exists():
            if archived.read_bytes() != raw:
                raise ValueError("归档与旧文件不匹配")
            source.unlink()
        else:
            source.rename(archived)
    backend = DeerMem.from_config(
        {
            "storage_path": str(target_root),
            "strict_user_scope": True,
            "token_counting": "char",
            "retrieval_adapter": "",
        }
    )
    try:
        current = backend.get_memory(user_id=user)
        expected = {f["id"]: f["content"] for f in plan["facts"]}

        def matches(value):
            return {
                f["id"]: f["content"] for f in value["facts"]
            } == expected and value["user"]["personalContext"]["summary"] == old[
                "summary"
            ]

        # 新仓库含任何事实或非空摘要都不允许当空仓库覆盖。
        occupied = bool(current["facts"]) or any(
            s.get("summary")
            for section in ("user", "history")
            for s in current.get(section, {}).values()
        )
        if occupied and not matches(current):
            raise ValueError("新仓库已有不同内容，保留旧文件，需人工合并")
        if not matches(current):
            backend.import_memory(plan, user_id=user)
        if not matches(backend.reload_memory(user_id=user)):
            raise ValueError("迁移后核对失败，保留源文件")
        if in_place:
            return {
                "status": "already_migrated" if using_archive else "migrated",
                "facts": len(expected),
            }
        if source.read_bytes() != raw:
            raise ValueError("迁移期间旧文件变化，停止改名")
        if archived.exists():
            if archived.read_bytes() != raw:
                raise ValueError("已归档文件与源不匹配")
            source.unlink()
        else:
            source.rename(archived)
        return {"status": "migrated", "facts": len(expected)}
    finally:
        backend.close()
