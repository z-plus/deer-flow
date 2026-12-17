"""对话管理 HTTP 适配：数据库为事实来源，不接收前端逐 token 回写。"""

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, ConfigDict
from app.auth.middleware import current_user
from mini_deerflow.runtime import RunNotFoundError

router = APIRouter(prefix="/api/threads", tags=["threads"])


class CreateThread(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LegacyChat(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    title: str = Field(default="新对话", max_length=256)
    messages: list[dict] = Field(default_factory=list, max_length=10000)


class LegacyImport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversations: list[LegacyChat] = Field(max_length=1000)


def store(request):
    result = request.app.state.conversation_store
    if result is None:
        raise HTTPException(503, "对话管理需要 database.backend 为 sqlite 或 postgres")
    return result


@router.get("")
async def list_threads(request: Request):
    """列出当前用户拥有的对话，供前端侧边栏恢复数据库中的对话目录。"""
    return await store(request).list(current_user(request).id)


@router.post("", status_code=201)
async def create_thread(body: CreateThread, request: Request):
    """为当前用户创建空对话并返回对话信息；此接口不会启动 Agent。"""
    return await store(request).create(current_user(request).id)


@router.post("/import")
async def import_threads(body: LegacyImport, request: Request):
    """将旧浏览器对话快照导入当前用户的数据库展示历史。

    导入不恢复 checkpoint、不重启历史任务；清除客户端运行时字段，
    并由 Store 检查归属及去重，不能通过旧 runId 读取其他人的运行。
    """
    # 客户端旧快照只能作为展示数据；不能借其 runId 引导服务端读取其他 Run。
    chats = [chat.model_dump() for chat in body.conversations]
    for chat in chats:
        for message in chat["messages"]:
            # runId 暂供 Store 对照本线程已有轮次去重；Store 保存前会删除它。
            for key in ("storedEvents", "cursor", "live"):
                message.pop(key, None)
    try:
        return await store(request).import_legacy(chats, current_user(request).id)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc


@router.get("/{thread_id}")
async def get_thread(thread_id: str, request: Request):
    """读取当前用户指定对话的详情、展示消息及已保存的 Run 事件。

    thread_id 是对话标识；同时核对 Run 是否仍在当前进程执行，
    补齐已结束运行的最终状态，并标记失去执行者的未完成记录。
    不直接返回模型 checkpoint；对话不存在或不属于当前用户时返回 404。
    """
    user_id = current_user(request).id
    repository = store(request)
    manager = request.app.state.run_manager
    result = await repository.detail(thread_id, user_id)
    if result is None:
        raise HTTPException(404, "会话不存在")
    for message in result["messages"]:
        if message.get("role") == "assistant":
            message.pop("interrupted", None)  # 旧迁移快照的标记不能代替本次判断。
            run_id = message.get("runId")
            if run_id:
                try:
                    owned = await manager.get_run(run_id, user_id=user_id)
                except RunNotFoundError:
                    run_id = None
                else:
                    if owned.thread_id != thread_id:
                        run_id = None
            message["live"] = bool(run_id and await manager.get_run_activity(run_id))
            if run_id and not message["live"]:
                # 任务一旦确实结束，本进程不会再为同一 run_id 创建生产者。
                # 补读最终元数据与事件，修复 detail 初读 running、读事件时
                # 已完成的竞争。旧浏览器导入没有 Run 记录时保留迁移快照。
                try:
                    latest = await manager.get_run(run_id, user_id=user_id)
                except RunNotFoundError:
                    pass
                else:
                    message["status"], message["error"] = (
                        latest.status.value,
                        latest.error or "",
                    )
                    message["storedEvents"] = await repository.history(run_id)
            terminal = next(
                (
                    event["data"]
                    for event in reversed(message.get("storedEvents", []))
                    if event["event"] == "status"
                    and isinstance(event["data"], dict)
                    and event["data"].get("status")
                    in ("completed", "failed", "cancelled")
                ),
                None,
            )
            if terminal is not None:
                # 已提交的终态事件是回答证据，不能被先前 running 快照盖掉。
                message["status"] = terminal["status"]
                message["error"] = terminal.get("error", "")
            if (
                message.get("status")
                in ("creating", "queued", "running", "waiting_approval")
                and not message["live"]
            ):
                message["interrupted"] = True
    return result
