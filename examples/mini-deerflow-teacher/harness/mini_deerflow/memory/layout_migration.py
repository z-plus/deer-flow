"""旧原始 ID 用户目录 → 现有 identity_key 用户目录下 memory 的停服迁移。

默认 dry-run；不猜用户名，不合并两个有不同内容的仓库。先复制到同根临时目录，
验证每个规范文件 SHA256，再原子发布 memory，最后验证 ZIP 备份并移除旧专用目录。
迁移不会接触 workspace/threads；索引是派生数据，新实例首次检索按新路径重建。
"""

from hashlib import sha256
import json
from pathlib import Path
import shutil
from uuid import uuid4
from zipfile import ZipFile, ZIP_DEFLATED

from mini_deerflow.sandbox.workspace import identity_key
from .vendor.deermem.core.paths import safe_user_id


def _inventory(directory):
    """只接受已停服的规范仓库；拒绝链接、未恢复日志和不认识的用户资源。"""
    allowed = {"memory.json", "agents", ".memory.lock"}
    if any(p.name not in allowed for p in directory.iterdir()):
        raise ValueError("旧目录含额外资源或恢复日志，请先处理，不自动移动")
    result = {}
    for path in directory.rglob("*"):
        if (
            path.is_symlink()
            or path.is_junction()
            or not path.resolve().is_relative_to(directory.resolve())
        ):
            raise ValueError("迁移拒绝符号链接或越界路径")
        if path.is_file() and path.name != ".memory.lock":
            result[path.relative_to(directory).as_posix()] = sha256(
                path.read_bytes()
            ).hexdigest()
    return result


def migrate_layout(root, user_id, *, apply=False):
    """root 为实际 storage_path；user_id 为账号逻辑 ID，不是邮箱或目录哈希。

    检查最终路径属于显式 root，再进行复制/改名。源与目标不同或目标非空时
    拒绝覆盖；发布后崩溃可在完全相同快照上重试，后续已更新则需人工合并。
    """
    root = Path(root).expanduser().resolve()
    user_key = identity_key(user_id)
    source = root / "users" / safe_user_id(user_id)
    target = root / "users" / user_key / "memory"
    for candidate in (source, target):
        if (
            candidate.is_symlink()
            or candidate.is_junction()
            or not candidate.resolve().is_relative_to(root)
            or candidate.resolve() == root
        ):
            raise ValueError("迁移路径不在指定根目录内")
    if not (source / "memory.json").exists():
        return {
            "status": "already_migrated"
            if (target / "memory.json").exists()
            else "missing"
        }
    manifest = json.loads((source / "memory.json").read_text(encoding="utf-8-sig"))
    if manifest.get("version") != "2.0" or "facts" in manifest:
        raise ValueError("本命令仅迁移上一版原始 ID 目录的规范 v2 仓库")
    files = _inventory(source)
    if target.exists() and _inventory(target) != files:
        raise ValueError("目标 memory 已有不同内容，拒绝覆盖或自动合并")
    if not apply:
        return {"status": "planned", "files": len(files), "target_user_key": user_key}
    temporary = root / "users" / user_key / f".memory-layout-{uuid4().hex}"
    temporary.parent.mkdir(parents=True, exist_ok=True)
    # 临时目录名称唯一；无递归删除。失败时保留现场，源仓库始终保留。
    if not target.exists():
        temporary.mkdir()
        for name in files:
            destination = temporary / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source / name, destination)
        if _inventory(temporary) != files or _inventory(source) != files:
            raise ValueError("复制期间源变化或目标校验失败，保留现场")
        temporary.rename(target)
    if _inventory(target) != files or _inventory(source) != files:
        raise ValueError("迁移发布核对失败，不归档源文件")
    backup = root / "memory-layout-backups" / user_key / f"{uuid4().hex}.zip"
    backup.parent.mkdir(parents=True, exist_ok=True)
    if not backup.resolve().is_relative_to(root) or not source.resolve().is_relative_to(
        root
    ):
        raise ValueError("最终归档路径越界")
    # 备份压成 ZIP，避免派生索引扫描器把归档 Markdown 当作活跃事实。
    # 写完逐文件校验后，才允许删除明确命名的旧专用仓库目录。
    with ZipFile(backup, "x", compression=ZIP_DEFLATED) as archive:
        for name in files:
            archive.write(source / name, name)
    with ZipFile(backup) as archive:
        if {
            name: sha256(archive.read(name)).hexdigest() for name in archive.namelist()
        } != files:
            raise ValueError("归档校验失败，不移除旧目录")
    if (
        _inventory(source) != files
        or not source.resolve().is_relative_to(root)
        or source.resolve() == root
    ):
        raise ValueError("移除旧目录前源变化或路径越界")
    shutil.rmtree(source)
    return {"status": "migrated", "files": len(files), "target_user_key": user_key}
