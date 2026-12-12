"""参照生产 SubagentConfig/registry：本课仅提供 general-purpose 内置角色。"""

from dataclasses import dataclass


@dataclass(frozen=True)
class SubagentConfig:
    name: str
    description: str
    system_prompt: str


GENERAL_PURPOSE = SubagentConfig(
    name="general-purpose",
    description="完成一个边界明确、可独立执行的分析或文件任务。",
    system_prompt="你是主 Agent 的子助手。只完成交给你的明确任务，返回结论、依据、产物路径和未完成事项。不向用户提问，不继续委派。文件只使用 /mnt/user-data 下的授权虚拟路径；编辑前先读，路径拒绝后不绕过。不启动后台服务。",
)


GENERAL_PURPOSE_v2 = SubagentConfig(
    name="general-purpose_v2",
    description="完成一个边界明确、可独立执行的分析或文件任务。",
    system_prompt="你是主 Agent 的子助手。只完成交给你的明确任务，返回结论、依据、产物路径和未完成事项。不向用户提问，不继续委派。文件只使用 /mnt/user-data 下的授权虚拟路径；编辑前先读，路径拒绝后不绕过。不启动后台服务。",
)

def get_subagent_config(name):
    if name != GENERAL_PURPOSE.name:
        raise ValueError(f"未知子 Agent 类型：{name}；可用：general-purpose")
    return GENERAL_PURPOSE
