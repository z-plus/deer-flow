"""技能加载证据和运行时工具策略。

生产对应 skill_context.py、tool_error_handling_middleware.py、
skill_tool_policy_middleware.py，以及 durable_context_middleware.py。
Teacher 将本课职责集中在一个中间件；不复制生产授权服务、slash 和凭据逻辑。
"""

from html import escape
import posixpath

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from mini_deerflow.skills.tool_policy import allowed_names

ENTRY_KEY = "skill_context_entry"


class SkillToolPolicyMiddleware(AgentMiddleware):
    def __init__(self, catalog):
        # 目录来自 Gateway 启动快照；共享对象里不保存某个用户的激活状态。
        self.catalog = catalog

    def _lookup(self, path):
        if not isinstance(path, str) or "\\" in path or ".." in path.split("/"):
            return None
        normalized = posixpath.normpath(path)
        return next(
            (
                s
                for s in self.catalog.skills.values()
                if s.enabled and s.virtual_path == normalized
            ),
            None,
        )

    def before_model(self, state, runtime):
        # 先于摘要执行：从成功 ToolMessage 的服务端印记提取引用，保存进 State。
        # 不从“模型说已读”或文档正文猜激活，也不把资源文件误当 SKILL.md。
        entries = {
            e["path"]: dict(e)
            for e in state.get("skill_context", [])
            if isinstance(e, dict) and isinstance(e.get("path"), str)
        }
        calls = {}
        for message in state.get("messages", []):
            if isinstance(message, AIMessage):
                for call in message.tool_calls:
                    if call.get("name") == "read_file":
                        calls[call.get("id")] = call.get("args", {}).get("path")
            elif isinstance(message, ToolMessage) and message.status != "error":
                entry = message.additional_kwargs.get(ENTRY_KEY)
                if not isinstance(entry, dict):
                    continue
                skill = self._lookup(entry.get("path"))
                called_skill = self._lookup(calls.get(message.tool_call_id))
                if skill is not None and called_skill == skill:
                    entries[skill.virtual_path] = {
                        "name": skill.name,
                        "path": skill.virtual_path,
                        "description": skill.description,
                    }
        updated = list(entries.values())
        return (
            {"skill_context": updated}
            if updated != state.get("skill_context", [])
            else None
        )

    async def abefore_model(self, state, runtime):
        # 只有内存遍历，不访问磁盘；直接调用同步纯逻辑不会阻塞文件/网络 I/O。
        return self.before_model(state, runtime)

    def _allowed(self, state):
        skills = []
        for entry in state.get("skill_context", []):
            if not isinstance(entry, dict):
                continue
            skill = self._lookup(entry.get("path"))
            if skill is None:
                # 未能解析的已有激活记录不能静默退回“没有限制”。
                return {"read_file"}
            skills.append(skill)
        return allowed_names(skills)

    def _model_request(self, request):
        allowed = self._allowed(request.state)
        updates = {}
        if allowed is not None:
            updates["tools"] = [
                t
                for t in request.tools
                if (t.get("name") if isinstance(t, dict) else t.name) in allowed
            ]
        entries = request.state.get("skill_context", [])
        if entries:
            # 摘要后仍可发现之前加载的技能；提醒是用户级上下文，不提升为系统指令。
            reminder = (
                "此前已加载的技能引用；应用其流程前请按需重读正文：\n"
                + "\n".join(
                    f"{escape(e['name'])}: {escape(e['path'])}" for e in entries
                )
            )
            updates["messages"] = [
                HumanMessage(content=reminder, name="active_skills"),
                *request.messages,
            ]
        return request.override(**updates) if updates else request

    def wrap_model_call(self, request, handler):
        return handler(self._model_request(request))

    async def awrap_model_call(self, request, handler):
        # await 等待下游真正的异步模型调用；不新建 Task、不吞取消。
        return await handler(self._model_request(request))

    def _blocked(self, request):
        allowed = self._allowed(request.state)
        name = request.tool_call.get("name")
        if allowed is not None and name not in allowed:
            return ToolMessage(
                content=f"工具 {name} 不在已加载技能的 allowed-tools 范围内。",
                name=name,
                tool_call_id=request.tool_call["id"],
                status="error",
            )
        return None

    def _stamp(self, request, result):
        # 必须等 handler 成功返回，不能在读取前激活。失败、取消、GraphBubbleUp
        # 都不会到这里；它们仍由现有错误中间件/运行时按原语义处理。
        if (
            request.tool_call.get("name") != "read_file"
            or not isinstance(result, ToolMessage)
            or result.status == "error"
        ):
            return result
        skill = self._lookup(request.tool_call.get("args", {}).get("path"))
        if skill is not None:
            result = result.model_copy(
                update={
                    "additional_kwargs": {
                        **result.additional_kwargs,
                        ENTRY_KEY: {
                            "path": skill.virtual_path,
                            "description": skill.description,
                        },
                    }
                }
            )
        return result

    def wrap_tool_call(self, request, handler):
        blocked = self._blocked(request)
        if blocked is not None:
            return blocked
        return self._stamp(request, handler(request))

    async def awrap_tool_call(self, request, handler):
        blocked = self._blocked(request)
        if blocked is not None:
            return blocked
        # 只在 await 成功后标记，CancelledError 不会被转换为普通错误。
        return self._stamp(request, await handler(request))
