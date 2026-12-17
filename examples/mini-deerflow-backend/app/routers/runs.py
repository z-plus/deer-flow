"""异步 Run 的 HTTP 适配层。

这里负责 HTTP 请求校验、状态码和响应序列化，不直接管理后台任务，也不
访问 RunManager 的内部字典。
"""

import json
from collections.abc import AsyncIterable
from datetime import datetime

from fastapi import APIRouter, Header, HTTPException, Request, status
from mini_deerflow.runtime import (
    RunNotFoundError,
    RunSnapshot,
    RunStatus,
)
from mini_deerflow.streaming.base import END_SENTINEL, HEARTBEAT_SENTINEL, StreamGap
from pydantic import BaseModel, Field, ConfigDict
from app.auth.middleware import current_user, owned_run
from starlette.responses import StreamingResponse
from typing import Literal
from mini_deerflow.runtime.approvals import ApprovalConflict
from mini_deerflow.runtime.runs import RunBusyError

from app.gateway.deps import get_run_manager

# 与 DeerFlow 相同：router 是模块级对象，由 Gateway 的 create_app() 统一挂载。
router = APIRouter(prefix="/api", tags=["runs"])


class CreateRunRequest(BaseModel):
    """创建异步 Run 的请求。

    只接收模型任务输入；user_id 由认证中间件确认，客户端额外自报会得到
    422。纯空格 message 仍交给 RunManager 的业务校验处理。
    """

    model_config = ConfigDict(extra="forbid")
    message: str = Field(min_length=1)
    approval_mode: Literal["request", "auto"] = "request"


class ApprovalDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["approve", "reject"]
    fingerprint: str = Field(min_length=64, max_length=64)


@router.get("/runs/{run_id}/approvals")
async def get_approvals(run_id: str, request: Request):
    """查询当前用户指定 Run 的审批快照，供前端恢复审批卡片。

    先校验 Run 归属；审批协调器为当前进程服务，不是重启后的任务恢复接口。
    """
    await owned_run(request, run_id)
    return get_run_manager(request).approvals.snapshot(run_id, current_user(request).id)


@router.post("/runs/{run_id}/approvals/{approval_id}")
async def decide_approval(
    run_id: str, approval_id: str, body: ApprovalDecision, request: Request
):
    """批准或拒绝指定工具调用，唤醒等待审批的后台执行。

    decision 为 approve/reject；fingerprint 必须匹配待审批参数，防止
    批准对象发生变化。归属先校验，审批过期或决定冲突返回 409。
    """
    await owned_run(request, run_id)
    try:
        return await get_run_manager(request).approvals.decide(
            run_id,
            current_user(request).id,
            approval_id,
            body.decision,
            body.fingerprint,
        )
    except ApprovalConflict as exc:
        raise HTTPException(409, str(exc)) from None


class RunResponse(BaseModel):
    """HTTP 层公开的 Run 信息。"""

    run_id: str
    thread_id: str
    user_id: str
    status: RunStatus
    created_at: datetime
    updated_at: datetime
    error: str | None = None

    @classmethod
    def from_snapshot(cls, snapshot: RunSnapshot) -> "RunResponse":
        """把 Harness 数据类型转换成稳定的 HTTP 响应模型。"""

        return cls(**snapshot.__dict__)


@router.post(
    "/threads/{thread_id}/runs",
    response_model=RunResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def create_run(
    thread_id: str,
    body: CreateRunRequest,
    request: Request,
) -> RunResponse:
    """在指定对话中提交用户消息，创建后台 Agent Run，返回 202 和运行标识。

    approval_mode 控制主智能体工具是否需要人工审批；用户身份由服务端取得。
    同一对话已有活跃运行时返回 409；此接口不订阅 SSE，客户端可另行连接。
    """

    # 获取RunManager
    manager = get_run_manager(request)
    try:
        snapshot = await manager.create_run(
            thread_id=thread_id,
            user_id=current_user(request).id,
            message=body.message,
            approval_mode=body.approval_mode,
        )
    except RunBusyError as e:
        raise HTTPException(409, str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e)) from e
    return RunResponse.from_snapshot(snapshot)


@router.get("/runs/{run_id}", response_model=RunResponse)
async def get_run(run_id: str, request: Request) -> RunResponse:
    """查询当前用户指定 Run 的状态、所属对话、时间及错误信息。

    仅查询，不创建或恢复后台任务；不存在或不属于当前用户时返回 404。
    """

    snapshot = await owned_run(request, run_id)
    return RunResponse.from_snapshot(snapshot)


def _encode_sse(event_id: str, event: str, data: object) -> str:
    """把内部事件编码为浏览器可识别的 SSE 文本帧。"""

    payload = json.dumps(data, ensure_ascii=False)
    return f"id: {event_id}\nevent: {event}\ndata: {payload}\n\n"


@router.post("/threads/{thread_id}/stream", response_model=None)
async def create_stream_run(
    thread_id: str, body: CreateRunRequest, request: Request
) -> StreamingResponse:
    """提交消息并创建 Run，立即以 SSE 订阅该运行的公开执行事件。

    相当于创建运行与订阅事件的便捷组合；事件包含服务端发布的消息、
    状态、审批及子任务进度，不代表模型内部的完整推理。
    断开连接只停止接收，后台 Run 继续执行；取消须调用取消接口。
    """

    # 获取RunManager
    manager = get_run_manager(request)
    try:
        snapshot = await manager.create_run(
            thread_id=thread_id,
            user_id=current_user(request).id,
            message=body.message,
            approval_mode=body.approval_mode,
        )
    except RunBusyError as e:
        raise HTTPException(409, str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e)) from e

    async def event_source() -> AsyncIterable:
        async for item in manager.stream(run_id=snapshot.run_id):
            if item is HEARTBEAT_SENTINEL:
                # SSE 注释不会触发业务事件，但能防止空闲连接被代理关闭。
                yield ": heartbeat\n\n"
            elif item is END_SENTINEL:
                yield _encode_sse("", "end", {})
            elif isinstance(item, StreamGap):
                yield _encode_sse(
                    "",
                    "gap",
                    {
                        "requested_event_id": item.requested_event_id,
                        "earliest_available_event_id": (
                            item.earliest_available_event_id
                        ),
                        "latest_available_event_id": (item.latest_available_event_id),
                    },
                )
            else:
                yield _encode_sse(item.id, item.event, item.data)

    return StreamingResponse(
        event_source(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Content-Location": f"api/runs/{snapshot.run_id}/stream",
        },
    )


@router.post("/runs/{run_id}/stream", response_model=None)
async def stream_run(
    run_id: str,
    request: Request,
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
) -> StreamingResponse:
    """订阅已有 Run 的 SSE 事件，也用于断线后的重连与历史事件重放。

    Last-Event-ID 指定上次收到的事件游标；不传则使用流服务默认起点。
    游标对应历史已不可用时发送 gap；心跳保持连接，end 表示流结束。
    此接口不新建 Run，断开连接不取消运行，连接前校验用户归属。
    """

    manager = get_run_manager(request)
    if run_id:
        try:
            await owned_run(request, run_id)
        except RunNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    async def event_source() -> AsyncIterable:
        async for item in manager.stream(
            run_id=run_id,
            last_event_id=last_event_id,
        ):
            if item is HEARTBEAT_SENTINEL:
                # SSE 注释不会触发业务事件，但能防止空闲连接被代理关闭。
                yield ": heartbeat\n\n"
            elif item is END_SENTINEL:
                yield _encode_sse("", "end", {})
            elif isinstance(item, StreamGap):
                yield _encode_sse(
                    "",
                    "gap",
                    {
                        "requested_event_id": item.requested_event_id,
                        "earliest_available_event_id": (
                            item.earliest_available_event_id
                        ),
                        "latest_available_event_id": (item.latest_available_event_id),
                    },
                )
            else:
                yield _encode_sse(item.id, item.event, item.data)

    return StreamingResponse(
        event_source(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache"},
    )


@router.delete("/runs/{run_id}", response_model=RunResponse)
async def cancel_run(run_id: str, request: Request) -> RunResponse:
    """请求取消当前用户指定 Run 的后台执行，并返回运行状态。

    DELETE 表示取消执行，不删除数据库中的对话、运行或事件历史；
    后台任务和审批等待的清理由 RunManager 负责。
    """
    manager = get_run_manager(request)
    await owned_run(request, run_id)
    try:
        snapshot = await manager.cancel_run(run_id)
    except RunNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return RunResponse.from_snapshot(snapshot)
