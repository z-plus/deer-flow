"""可信操作员技能目录：启动发现，模型按需读；不执行技能中的脚本。

参照 DeerFlow skills/types.py、parser.py、storage/skill_storage.py。
本课只有 public 技能；不接受尚未实现的工具授权和凭据声明，避免假授权。
"""

from dataclasses import dataclass
from html import escape
from pathlib import Path, PurePosixPath
import re

import yaml
from langchain.agents.middleware import AgentMiddleware
from mini_deerflow.skills.tool_policy import parse_allowed_tools


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    directory: Path
    enabled: bool
    allowed_tools: tuple[str, ...] | None = None

    @property
    def virtual_path(self):
        return f"/mnt/skills/public/{self.directory.name}/SKILL.md"


class SkillCatalog:
    """一个 Agent 生命周期内共享只读元数据，不把宿主路径写入 checkpoint。"""

    def __init__(self, root: str, enabled: list[str]):
        # expanduser 将~/.mini-deerflow
        # → C:\Users\Lenovo\.mini-deerflow
        # resolve将 C:\Users\Lenovo\.mini-deerflow\skills\..\skills
        # → C:\Users\Lenovo\.mini-deerflow\skills
        self.root = Path(root).expanduser().resolve()
        self.skills = {}
        if not self.root.is_dir():
            raise ValueError("skills.root 必须是存在的可信目录")
        # 读取文件夹中的所有技能
        for directory in sorted(self.root.iterdir()):
            if not directory.is_dir():
                continue
            # 目录禁止用链接转移到其他位置
            if directory.is_symlink() or directory.resolve().parent != self.root:
                raise ValueError("技能目录不允许链接到其他位置")
            # skill固定文件
            source = directory / "SKILL.md"
            if not source.is_file():
                continue
            text = self._read(directory, source)
            match = re.match(r"\A---\s*\n(.*?)\n---(?:\s*\n|$)", text, re.S)
            metadata = yaml.safe_load(match.group(1)) if match else None
            if not isinstance(metadata, dict):
                raise ValueError(f"技能 {directory.name} 缺少 YAML frontmatter")
            name, description = metadata.get("name"), metadata.get("description")
            if not isinstance(name, str) or not re.fullmatch(
                r"[a-z0-9]+(?:-[a-z0-9]+)*", name
            ):
                raise ValueError("技能 name 必须是小写短横线名称")
            if not isinstance(description, str) or not description.strip():
                raise ValueError(f"技能 {name} 缺少 description")
            if any(
                key in metadata for key in ("required-secrets", "secrets-autonomous")
            ):
                raise ValueError(f"技能 {name} 使用了本课尚未实现的授权字段")
            if name in self.skills:
                raise ValueError(f"技能名称重复：{name}")
            self.skills[name] = Skill(
                name,
                description.strip(),
                directory,
                name in enabled,
                parse_allowed_tools(metadata.get("allowed-tools")),
            )
        if set(enabled) - self.skills.keys():
            raise ValueError("skills.enabled 包含不存在的技能")

    @staticmethod
    def _read(directory, source):
        # resolve 后再次约束具体资源；不能只检查 SKILL.md 而漏掉 references 链接。
        target = source.resolve()
        if not target.is_relative_to(directory.resolve()) or source.is_symlink():
            raise PermissionError("技能资源越界或为链接")
        # 暂时不需要这个设置
        # if target.stat().st_size > 1024 * 1024:
        #     raise ValueError("技能资源不能超过 1 MiB")
        return target.read_text(encoding="utf-8-sig")

    def read(self, path):
        parts = PurePosixPath(path).parts
        if (
            "\\" in path
            or ".." in parts
            or len(parts) < 6
            or parts[:4] != ("/", "mnt", "skills", "public")
        ):
            raise PermissionError("技能路径不合法")
        skill = next(
            (s for s in self.skills.values() if s.directory.name == parts[4]), None
        )
        if skill is None or not skill.enabled:
            raise PermissionError("技能不存在或未启用")
        return self._read(skill.directory, skill.directory.joinpath(*parts[5:]))

    def prompt(self):
        # 名称、说明和路径是数据，XML 转义避免 frontmatter 破坏清单结构。
        rows = [
            f"<skill><name>{escape(s.name)}</name><description>{escape(s.description)}</description><path>{escape(s.virtual_path)}</path></skill>"
            for s in self.skills.values()
            if s.enabled
        ]
        return (
            "\n技能按需加载：匹配任务后先 read_file 读取 SKILL.md，再按需读取 references 等资源。技能不授予额外工具权限，不可绕过路径限制；不能执行未获授权的命令。\n<available_skills>\n"
            + "\n".join(rows)
            + "\n</available_skills>"
        )


class SkillsMiddleware(AgentMiddleware):
    """只把服务对象放进本次 Run 的 runtime.context，绝不持久化到 State。"""

    def __init__(self, catalog):
        self.catalog = catalog

    def before_agent(self, state, runtime):
        if not isinstance(runtime.context, dict):
            raise ValueError("Skills 需要字典 context")
        runtime.context["_skills_catalog"] = self.catalog

    async def abefore_agent(self, state, runtime):
        # 这里只赋值，不做磁盘 I/O；因此无需 to_thread，也无需新建 Task。
        self.before_agent(state, runtime)
