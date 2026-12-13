"""把子消息变成可展示步骤；参照生产 subagents/step_events.py。

先看一个例子：子 Agent 计算 1+2。
    H：HumanMessage("计算1+2")
    A：AIMessage(id="a", tool_calls=[add(1, 2)])
    T：ToolMessage(id="t", content="3")
    B：AIMessage(id="b", content="答案是3")

values 流不是每次只给一条新消息，而可能依次给：
    第一帧 [H, A]       → 新采集步骤 A，HumanMessage 不展示为子执行步骤。
    第二帧 [H, A, T]    → A 已见过，只增加 T。
    第三帧 [H, A, T, B] → 只增加 B。
    第四帧再次给同一列表 → 不增加步骤。
最终 steps=[A的紧凑副本, T的紧凑副本, B的紧凑副本]。

build_step 负责“单条消息怎样展示”，StepCollector 负责“哪条消息是新步骤”。
本文件不运行模型、不发布 SSE、不统计 Token，也不做线程调度。
Executor 在进度锁内调用采集器，再由父工具读取快照、发布 task_running。

只保存可展示的 AI 请求与 Tool 结果，不把原始图状态或二进制媒体传给前端。
例如 max_chars=4 时，"abcdef" 只展示 "abcd" 并标记 truncated=True；
原消息仍为 "abcdef"。显示截断不修改模型上下文、文件产物或 Token 统计。
"""

import json
from copy import deepcopy

from langchain_core.messages import AIMessage, ToolMessage


def build_step(message, max_chars):
    """从一条真实消息提取展示副本；不是把真实消息替换为短版本。

    AIMessage 展示文本和“提出的工具调用”，ToolMessage 展示执行结果与状态。
    提出 add 调用不等于 add 已成功，必须结合后续工具结果理解。
    """
    # 系统指令和用户任务用于指导执行，不属于本课的子执行步骤卡片。
    if not isinstance(message, (AIMessage, ToolMessage)):
        return None
    content = message.content
    if isinstance(content, list):
        # 多模态 content 可以包含文本块和媒体块。这里只提取文本，避免
        # 把图片/base64 等作为普通步骤文本发送；不改原始 content。
        content = "\n".join(
            b if isinstance(b, str) else b.get("text", "")
            for b in content
            if isinstance(b, str)
            or isinstance(b, dict)
            and isinstance(b.get("text"), str)
        )
    text = content if isinstance(content, str) else ""
    result = {
        "type": message.type,
        "content": text[:max_chars],
        "truncated": len(text) > max_chars,
    }
    if message.id:
        result["id"] = message.id
    if isinstance(message, AIMessage):
        calls = []
        for call in message.tool_calls:
            args = call.get("args", {})
            serialized = json.dumps(args, ensure_ascii=False, default=str)
            # 参数在长度可控时保留结构，前端可展开字段；deepcopy 避免原参数
            # 后续被其他代码修改时，已采集的步骤也悄悄变化。
            bounded = {
                "id": call.get("id"),
                "name": call.get("name"),
                "args": deepcopy(args),
            }
            if len(serialized) > max_chars:
                # 大型 write_file 参数也可能包含整份文件内容，所以除了文本
                # 还要限制参数展示。截断后 args 是字符串预览，标记类型变化。
                bounded.update(args=serialized[:max_chars], args_truncated=True)
            calls.append(bounded)
        result["tool_calls"] = calls
    else:
        result.update(
            name=message.name, tool_call_id=message.tool_call_id, status=message.status
        )
    return result


class StepCollector:
    """保存本次子执行的展示步骤，调用方负责线程锁。

    _prefix 只记录上次消息顺序的 (type, id)，用于定位本次要扫描的区间。
    _seen 记录已经采集的步骤身份，用于真正去重；两者不是同一种游标。
    """

    def __init__(self):
        self.steps = []
        self._prefix = ()
        self._seen = set()

    def capture(self, messages, max_chars):
        """例：[H,A,T] → [H,A,T,B] 时，从旧末条 T 开始复查，再采集 B。

        摘要后 [H,A,T,B] → [T,B]，前缀不再相同，改从0重扫；_seen 仍在，
        所以不会重新追加 T、B。此后出现新消息 C，仍能正常追加。
        """
        signature = tuple((m.type, m.id) for m in messages)
        previous = len(self._prefix)
        start = max(0, previous - 1) if signature[:previous] == self._prefix else 0
        # 复查旧末条是为了处理无 ID 消息在相同位置发生内容变化的场景。
        # 一帧可能同时新增多个 ToolMessage，下面必须遍历，不能只看最后一个。
        for message in messages[start:]:
            step = build_step(message, max_chars)
            if step is None:
                continue
            key = (
                # 有消息 ID 时，以稳定身份去重；没有 ID 才用展示内容签名。
                # 同 ID 的预算/技能中间件副本不当成新的模型执行步骤。
                (message.type, message.id)
                if message.id
                else (
                    message.type,
                    json.dumps(step, sort_keys=True, ensure_ascii=False, default=str),
                )
            )
            if key not in self._seen:
                self._seen.add(key)
                self.steps.append(step)
        self._prefix = signature
