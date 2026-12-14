from __future__ import annotations

from typing import Sequence, TypedDict

from langchain.agents import create_agent
from langchain_core.language_models import BaseChatModel
from langgraph.checkpoint.base import BaseCheckpointSaver

from langchain_core.tools import BaseTool

from mini_deerflow.agents.thread_state import ThreadState
from mini_deerflow.config import load_config


class RequestContext(TypedDict):
    """每次 Run 的身份上下文；工作目录中间件据此计算用户/thread 路径。"""

    thread_id: str
    user_id: str


def _build_middleware(
    model,
    *,
    config=None,
    workspace_root=None,
    summary_trigger_tokens=None,
    loop_warn_threshold=None,
    loop_hard_limit=None,
    skills_catalog=None,
    memory_manager=None,
    memory_policy=False,
):
    """与作业一样从模型依赖组装中间件，目录根由 Gateway 启动配置注入。"""
    # 延迟导入：中间件会使用 agents.thread_state，包初始化时不能反向
    # 再导入尚未加载完的 guards；只有实际创建 Agent 才需要组装工厂。
    from mini_deerflow.middleware import create_guard_middlewares

    config = config if config is not None else load_config()
    if workspace_root is not None:
        from mini_deerflow.sandbox.sandbox_provider import get_sandbox_provider

        # 独立 Python 调用也走相同策略工厂；Gateway 已初始化时校验配置一致。
        from dataclasses import replace

        get_sandbox_provider(replace(config.sandbox_config(), base_dir=workspace_root))
    middlewares = create_guard_middlewares(
        config=config,
        summary_model=model,
        summary_trigger_tokens=summary_trigger_tokens,
        warn_threshold=loop_warn_threshold,
        hard_limit=loop_hard_limit,
        # 阶段 7：可选存储根；没有配置时保持早期课程行为。
        workspace_root=workspace_root,
        memory_manager=memory_manager,
        memory_policy=memory_policy,
    )
    if skills_catalog is not None:
        from mini_deerflow.skills.catalog import SkillsMiddleware
        from mini_deerflow.skills.middleware import SkillToolPolicyMiddleware

        middlewares.append(SkillsMiddleware(skills_catalog))
        # before_model 必须先提取技能证据，再让摘要删除旧工具消息。
        middlewares.insert(0, SkillToolPolicyMiddleware(skills_catalog))
    return middlewares


def make_lead_agent(
    model: BaseChatModel,
    tools: Sequence[BaseTool],
    checkpointer: BaseCheckpointSaver | None = None,
    *,
    config=None,
    loop_warn_threshold: int | None = None,
    loop_hard_limit: int | None = None,
    summary_trigger_tokens: int | None = None,
    workspace_root=None,
    skills_catalog=None,
    memory_manager=None,
):
    """正式 Agent 唯一工厂，与作业统一在 agent.py。

    模型、工具和 checkpointer 由调用者创建；本函数只负责组装。
    workspace_root 交给 ThreadDataMiddleware，文件目录初始化发生在
    before_agent，而不是导入模块或创建 Agent 时。
    """
    config = config if config is not None else load_config()
    # Gateway 传入启动目录快照；独立调用也必须完成发现与启用校验。
    if skills_catalog is None:
        from mini_deerflow.skills.catalog import SkillCatalog

        skills_catalog = SkillCatalog(config.skills.root, config.skills.enabled)
    return create_agent(
        model=model,
        tools=list(tools),
        system_prompt="你是一个人工智能助手，帮助用户准确地完成任务。文件工具使用 /mnt/user-data/workspace、/mnt/user-data/uploads、/mnt/user-data/outputs 虚拟路径。编辑已有文件前先 read_file；写后再编辑需要重读。host bash 默认关闭；操作员显式开启后才可用。路径拒绝后不得改用命令绕过。bash 使用当前 workspace 为工作目录，使用相对路径或上述虚拟路径；Windows 为 PowerShell。不要启动后台服务。"
        + skills_catalog.prompt(),
        state_schema=ThreadState,
        context_schema=RequestContext,
        checkpointer=checkpointer,
        middleware=_build_middleware(
            model,
            memory_manager=memory_manager,
            memory_policy=True,
            skills_catalog=skills_catalog,
            config=config,
            workspace_root=workspace_root,
            summary_trigger_tokens=summary_trigger_tokens,
            loop_warn_threshold=loop_warn_threshold,
            loop_hard_limit=loop_hard_limit,
        ),
    )
