"""从当前仓库固定快照 DeerMem 可移植核心，仅添加中文导航和重定向宿主契约。

例：生产修复 FTS5 或事实事务后，维护者显式运行此脚本，再执行教学回归。
不是运行时动态导入 backend，也不修改生产文件；打包后的 Teacher 独立运行。
快照记录每个原文件 SHA256 和仓库修订，便于核对来源，避免手写近似算法漂移。
"""

import ast
import hashlib
import json
from pathlib import Path
import subprocess


METHOD_NOTES = {
    "apply_changes": "定点事务：校验共享及事实修订前置条件，只改目标文件。\n返回可能只是增量；需要完整文档必须由公开接口重读。",
    "_commit_changes_locked": "先备份目标并写 prepared 日志，再写事实和摘要，最后 committed。\n中途失败由下次读前恢复；单个 JSON 原子替换不能冒充多文件事务。",
    "_recover_if_needed": "读写前恢复：prepared 回滚，committed 保留新状态。\n未知状态或不可信路径应拒绝，不随意删除规范事实。",
    "search_facts": "先比较作用域签名识别其他实例提交，再查派生索引。\n脏索引可重建；失败回退仍绑定用户/agent，不能扩大搜索范围。",
    "rebuild_index": "扫描完整规范事实而不是某一页；代际围栏保护并发刷新。\n索引是可丢弃派生数据，不能反过来当 Markdown 的权威来源。",
    "_finalize_update": "解析提案并应用到快照副本，提交成功才返回成功。\n共享修订冲突后重新加载并重算整批，不能重放过期删除/裁剪决定。",
    "_apply_updates": "确定性门禁：作用域、持久性、授权类型、置信度及替换关联。\n再执行强化、审查、去重、容量限制和整合，模型提案不是直接数据库指令。",
    "_feed_after_watermark": "根据消息身份定位新增后缀，摘要后不依赖旧下标。\n找不到水位时允许重提，不静默跳过新消息，也不将其冒充 Token 计费。",
    "_watermark_set": "成功处理后推进有界 LRU；重启或淘汰可能重新提取一批。\n规范记忆已持久化不代表这个内存缓存也会恢复。",
    "_prepare_update_prompt": "当前记忆和对话放 HumanMessage，生产 YAML 约束提取。\n审查/整合候选由服务端筛选，不能让模型随意审查所有事实。",
    "_enqueue_locked": "按用户/thread/agent 合并信号并保留首次到达时间。\n紧急与普通快照分开，背压保护即将被摘要删除的素材。",
    "flush_sync": "先等待在途线程，再排空待办，共用截止时间预算。\nFalse 不代表完成，更不代表同步模型已被强杀。",
    "get_context": "加载共享摘要与 agent 事实，按相关性、类别和预算形成正文。\n宿主仍保持用户角色及冻结快照，记忆不能成为系统授权。",
    "search": "默认 FTS5/BM25，可切换词法相关性/多样性策略。\n类别过滤在 top_k 前；候选始终属于当前用户与 agent。",
}


def adapt_layout(text, filename):
    """用户授权的唯一路径适配：复用 workspace 的 SHA256 用户目录并加 memory。

    同时调整全量索引重建的目录归属检查，否则新路径会被误认成越权事实。
    不改变事实格式、修订、更新或排序算法；源表达式变化必须重新核对，不能
    无声应用过期补丁。SOURCE.json 明确记录这项相对生产默认布局的差异。
    """
    replacements = {
        "paths.py": [
            (
                "uid = safe_user_id(user_id)",
                'safe_user_id(user_id)\n        uid = hashlib.sha256(user_id.encode("utf-8")).hexdigest()',
            ),
            (
                'bucket = root / "users" / uid',
                'bucket = root / "users" / uid / "memory"',
            ),
        ],
        "storage.py": [
            ("    safe_user_id,\n", ""),  # 宿主哈希校验替代后，移除未使用的路径导入。
            (
                'candidates = root.glob("**/facts/**/*.md")',
                'candidates = root.glob("users/*/memory/agents/*/facts/**/*.md")',
            ),
            (
                "safe_user_id(original_user) != expected_user_bucket",
                'hashlib.sha256(original_user.encode("utf-8")).hexdigest() != expected_user_bucket',
            ),
        ],
    }
    for original, replacement in replacements.get(filename, []):
        if text.count(original) != 1:
            raise ValueError(f"生产 {filename} 路径表达式变化，请人工核对宿主适配")
        text = text.replace(original, replacement)
    return text


def annotate(text):
    """仅插入中文注释；验收会比较生产与快照 AST，防止算法发生变化。"""
    lines = text.splitlines(keepends=True)
    inserts = {}
    for node in ast.walk(ast.parse(text)):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name in METHOD_NOTES
        ):
            inserts[node.lineno - 1] = "".join(
                " " * node.col_offset + "# " + line + "\n"
                for line in METHOD_NOTES[node.name].splitlines()
            )
    return "".join(inserts.get(index, "") + line for index, line in enumerate(lines))


def main():
    project = Path(__file__).resolve().parents[1]
    repo = project.parents[1]
    source = repo / "backend/packages/harness/deerflow/agents/memory"
    output = project / "harness/mini_deerflow/memory/vendor"
    output.mkdir(parents=True, exist_ok=True)
    (output / "__init__.py").write_text(
        '"""当前仓库 DeerMem 生产快照；教学适配层不重写其存储、检索、更新算法。"""\n',
        encoding="utf-8",
    )
    manifest = {
        "revision": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=repo, text=True
        ).strip(),
        "files": {},
    }
    manifest["host_path_layout"] = "users/{identity_key(user_id)}/memory"
    manifest["host_path_changes"] = ["deermem/core/paths.py", "deermem/core/storage.py"]
    notes = {
        "storage.py": "事实仓库：摘要清单与事实 Markdown 分离；用户锁、修订前置条件、恢复日志保护多文件提交。索引是派生数据。重点阅读 apply_changes、_recover、search_facts。",
        "retrieval.py": "检索：FTS5/BM25、时效与置信度排序、用户/agent 过滤。索引可重建，无法代替事实 Markdown。重点阅读 search 与 FTS5RetrievalAdapter。",
        "updater.py": "更新：结构化提案经过 scope/durability/authority、置信度、替换关联门禁，再合并、强化、纠正、遗忘、整合与容量淘汰；成功才推进有界水位。重点阅读 _finalize_update、_apply_updates。",
        "queue.py": "队列：每个 user/thread/agent 独立防抖和最长延期；信号并集、紧急快照独立、背压和关闭排空。Timer 不能跨进程恢复。重点阅读 _enqueue_locked、flush_sync。",
        "relevance.py": "相关性：有界词法分词、IDF、置信度混合与多样性选择；这是确定性词法检索，不是向量检索。",
        "eviction.py": "容量：默认置信度策略及可选 hybrid-v1，结合明确确认、访问热度、纠正保留位，保证容量决策一致。",
        "prompt.py": "提示组装：加载生产 YAML，按预算注入摘要/事实与保证类别；事实内容转义，不能提升为系统授权。",
        "message_processing.py": "素材：过滤调用意图和隐藏上下文，识别无意义确认、纠正与强化等信号；信号不是写权限。",
        "paths.py": "路径：可信用户安全化、默认 agent 桶、事实哈希分片和本地派生索引目录，禁止模型指定磁盘目标。",
        "deer_mem.py": "后端门面：连接仓库、更新器、队列、格式化注入及两种检索策略；教学 local.py 负责生命周期与可信身份适配。",
        "config.py": "生产配置：存储、检索、门禁、过期审查、整合和淘汰参数；教学 YAML 通过 backend_config 原样验证，不另设同名近似规则。",
    }
    core_source = source / "backends/deermem"
    for path in (core_source / "deermem").rglob("*"):
        if not path.is_file() or path.suffix not in (".py", ".yaml"):
            continue
        relative = path.relative_to(core_source)
        target = output / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        raw = path.read_bytes()
        manifest["files"][str(path.relative_to(repo)).replace("\\", "/")] = (
            hashlib.sha256(raw).hexdigest()
        )
        text = adapt_layout(raw.decode("utf-8-sig"), path.name)
        if path.suffix == ".py":
            text = (
                "# 中文导读："
                + notes.get(
                    path.name,
                    "生产 DeerMem 可移植核心，算法保持原样；从上层 local.py 和讲义进入阅读。",
                )
                + "\n# 本文件由 scripts/sync_deermem.py 生成；功能修改应先核对生产源，再更新快照。\n"
                + annotate(text)
            )
        target.write_text(text, encoding="utf-8")
    path = core_source / "deer_mem.py"
    raw = path.read_bytes()
    manifest["files"][str(path.relative_to(repo)).replace("\\", "/")] = hashlib.sha256(
        raw
    ).hexdigest()
    text = raw.decode("utf-8-sig").replace(
        "from deerflow.agents.memory.manager import", "from .contract import"
    )
    (output / "deer_mem.py").write_text(
        "# 中文导读：" + notes["deer_mem.py"] + "\n" + annotate(text), encoding="utf-8"
    )
    # 只提取生产接口定义，不携带生产全局单例、宿主配置、扩展发现或观测服务。
    # 保留 Pydantic 字段、能力校验与公开错误类型，DeerMem 本身无需改写。
    path = source / "manager.py"
    raw = path.read_bytes()
    original = raw.decode("utf-8-sig")
    tree = ast.parse(original)
    selected = [
        ast.get_source_segment(original, n)
        for n in tree.body
        if isinstance(n, ast.ClassDef)
        or isinstance(n, ast.FunctionDef)
        and n.name == "context_query_kwargs"
    ]
    # 只保留后端公共契约，排除宿主 LangfuseMemoryCallbacks。
    selected = [
        s for s in selected if not s.startswith("class LangfuseMemoryCallbacks")
    ]
    imports = """from __future__ import annotations
import inspect
from abc import abstractmethod
from collections.abc import Callable
from typing import Any, ClassVar, Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
"""
    (output / "contract.py").write_text(
        '"""生产后端契约快照；仅保留接口，不安装宿主单例或生产 Gateway。"""\n'
        + imports
        + "\n\n"
        + "\n\n".join(selected)
        + "\n",
        encoding="utf-8",
    )
    manifest["files"][str(path.relative_to(repo)).replace("\\", "/")] = hashlib.sha256(
        raw
    ).hexdigest()
    (output / "SOURCE.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (output / "LICENSE").write_bytes((repo / "LICENSE").read_bytes())
    print(f"已固定 {len(manifest['files'])} 个生产源文件到 {output}")


if __name__ == "__main__":
    main()
