"""仅主 Agent 的人工工具审批；子图不安装本中间件。

例：request 模式调用 write_file 时先等待用户决定，批准后才 handler；拒绝
返回配对 ToolMessage。auto 模式跳过人工确认，权限、审计和工具检查仍执行。
task 是委派入口，本轮按用户要求不审批子 Agent，因此不把它当主写工具拦截。
"""

from copy import deepcopy

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage

from mini_deerflow.runtime.approvals import APPROVAL_KEY


class MainToolApprovalMiddleware(AgentMiddleware):
    def __init__(self, read_only_tools, timeout_seconds):
        super().__init__()
        self.read_only_tools = frozenset(read_only_tools)
        self.timeout_seconds = timeout_seconds

    def _prepare(self, request):
        context = request.runtime.context
        # 独立嵌入图未指定模式时保留原来的调用行为；Gateway 总是明确传入模式。
        mode = (
            context.get("approval_mode", "auto")
            if isinstance(context, dict)
            else "auto"
        )
        name = request.tool_call.get("name")
        if mode == "auto" or name == "task" or name in self.read_only_tools:
            return None
        handle = context.get(APPROVAL_KEY) if isinstance(context, dict) else None
        if handle is None:
            raise RuntimeError("审批服务不可用，拒绝执行需要审批的工具")
        # 界面展示与执行借用同一份参数副本，不接受批准接口重新传入工具参数。
        return handle, request.override(tool_call=deepcopy(request.tool_call))

    @staticmethod
    def _rejected(request):
        return ToolMessage(
            content="本次工具调用未获批准，未执行。请遵守决定，不要通过其他工具绕过。",
            name=request.tool_call["name"],
            tool_call_id=request.tool_call["id"],
            status="error",
            additional_kwargs={"approval_decision": "rejected"},
        )

    async def awrap_tool_call(self, request, handler):
        prepared = self._prepare(request)
        if prepared is None:
            return await handler(request)
        handle, frozen = prepared
        if not await handle.ask(frozen.tool_call, self.timeout_seconds):
            return self._rejected(frozen)
        return await handler(frozen)

    def wrap_tool_call(self, request, handler):
        prepared = self._prepare(request)
        if prepared is None:
            return handler(request)
        handle, frozen = prepared
        if not handle.ask_sync(frozen.tool_call, self.timeout_seconds):
            return self._rejected(frozen)
        return handler(frozen)
