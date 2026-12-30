"""主工具的运行中审批协调器；不运行模型，也不直接执行工具。

例：write_file → 发布 pending → 等 Future → HTTP 批准并先落事件 → 唤醒工具。
工具在原协程继续，所以预算、读取版本和 Sandbox 引用都保留，不重放副作用。
这里只支持当前进程活跃 Run；重启不恢复等待中的 Python 协程。

完整例子：主 Agent 想执行 write_file(path="a.txt", content="hello")。
1. 审批中间件调用 ApprovalHandle.ask(call)，句柄自动补上当前 run_id。
2. ApprovalService.ask 创建审批记录，将 Run 改为 waiting_approval，发布参数卡片。
3. 工具调用停在 await Future；Gateway 循环可以继续处理其他 HTTP 请求。
4. 用户点击批准，HTTP 路由完成身份检查后调用 decide(..., "approve", fingerprint)。
5. decide 先保存决定事件，再将 Future 设为 True；原中间件恢复并执行工具。
   如果结果为 False，中间件返回拒绝的 ToolMessage，不执行该工具。

注意：Future 是内存里的“一次性结果通知”，不是数据库记录，也不是子线程。
本模块仅协调许可；真正执行工具、生成 ToolMessage 的职责在审批中间件。
"""

import asyncio
from concurrent.futures import CancelledError as FutureCancelledError
from copy import deepcopy
from dataclasses import dataclass, field
import hashlib
import json
from uuid import uuid4

from .cancellation import await_drained
from .run_schemas import RunStatus

APPROVAL_KEY = "_main_tool_approval"


class ApprovalConflict(ValueError):
    """审批已结束、参数证据不匹配或本进程不再持有执行。"""


@dataclass
class _Record:
    """一次工具调用的审批记录；同一个 Run 可以并行拥有多条。

    payload：可序列化的界面/事件数据，不包含 Future。
    future：等待用户决定的通知，True=批准，False=拒绝，取消=结束等待。
    decision：None 表示尚未决定；作出决定后用于识别重复或冲突的提交。
    ready：初始状态和审批事件都发布成功后才允许快照展示。
    """

    payload: dict
    future: asyncio.Future
    deadline: float = 0.0
    decision: str | None = None
    ready: bool = False


@dataclass
class _Run:
    """一个活跃主 Run 的审批集合。

    user_id 用于服务层再次核对归属；mode 记录本次固定的审批模式，
    实际是否拦截由中间件依据 context 判断。records 每个实例独立创建，
    避免多个 Run 共用同一个可变字典。
    """

    user_id: str
    mode: str
    records: dict = field(default_factory=dict)


class ApprovalHandle:
    """绑定到一个主 Run 的句柄，只放 context，不进入 State/checkpoint。"""

    def __init__(self, service, run_id):
        """绑定共享审批服务与当前 Run，中间件无需自行查找 Run 身份。"""
        self.service, self.run_id = service, run_id

    async def ask(self, call, timeout_seconds):
        """异步入口：提交模型生成的工具调用，等待本次调用的批准结果。

        call 包含 name、args、id；await 只挂起当前调用，不阻塞 Gateway 循环。
        取消异常保持向上传递，不能将取消误当成批准或普通工具失败。
        """
        return await self.service.ask(self.run_id, call, timeout_seconds)

    def ask_sync(self, call, timeout_seconds):
        """供同步工具包装器使用，将审批协程交回 Gateway 所属循环。

        例如同步包装器在工作线程运行：该线程不能直接 await，于是通过
        run_coroutine_threadsafe 投递协程，再阻塞当前工作线程等待结果。
        Gateway 自身仍可处理批准 HTTP 请求，随后唤醒这个工作线程。
        """
        try:
            # 这里只能拿到“当前线程正在运行”的循环；普通工作线程没有循环，
            # get_running_loop 会抛 RuntimeError，此时用 None 表示即可。
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is self.service.loop:
            # 若在 Gateway 循环线程调用 result()，会堵住处理批准请求的循环，
            # 形成自己等待自己的死锁，因此明确要求改走异步入口。
            raise RuntimeError("不能在审批循环中同步阻塞，请使用异步 Agent")
        # 同步工具线程也能借用 Gateway 的审批服务。取消 Run 会唤醒等待，
        # 不允许线程在取消后继续执行 handler。
        receipt = asyncio.run_coroutine_threadsafe(
            self.ask(call, timeout_seconds), self.service.loop
        )
        try:
            # receipt 是 concurrent.futures.Future；result() 是阻塞方法。
            # 它不是 asyncio.Future，所以这里不能直接写 await receipt。
            return receipt.result()
        except FutureCancelledError:
            # 将跨线程通知的取消转换回 asyncio 控制信号，便于上层统一清理。
            raise asyncio.CancelledError from None


class ApprovalService:
    """由 RunManager 持有的审批服务，所有共享状态在同一个 Gateway 循环操作。"""

    def __init__(self, bridge, set_status, accepting):
        """保存依赖；构造时不要求已经进入事件循环。

        bridge：发布审批事件，沿现有事件存储/SSE 通道展示给前端。
        set_status：RunManager 的异步回调，负责更新及发布 Run 状态。
        accepting：同步回调，判断 Run 是否仍活跃且未取消、未进入收尾。
        """
        self.bridge, self.set_status, self.accepting = bridge, set_status, accepting
        self.runs = {}
        # 发布事件/更新状态包含 await，期间其他协程可能执行。锁保证审批的
        # 创建、决定、取消不会交叉修改同一份记录；它不是跨进程或数据库锁。
        self.lock = asyncio.Lock()
        self.loop = None

    def register(self, run_id, user_id, mode):
        """在启动主 Run Task 前登记审批集合，返回只属于本次 Run 的句柄。

        RunManager 在 Gateway 循环中调用；此处没有 await，登记过程不会在
        同一循环内被其他协程插入。所有 Run 应由该服务所属的同一个循环登记。
        """
        self.loop = asyncio.get_running_loop()
        self.runs[run_id] = _Run(user_id, mode)
        return ApprovalHandle(self, run_id)

    def snapshot(self, run_id, user_id):
        """给刷新页面返回当前进程的审批快照，不从历史事件恢复执行权。

        不存在或归属不符时返回空快照；HTTP 层还会先做 owned_run 检查。
        本方法在 Gateway 循环执行且没有 await，无需等待异步锁。创建阶段
        可能正停在发布事件的 await，因此只展示 ready 的记录。
        """
        run = self.runs.get(run_id)
        if run is None or run.user_id != user_id:
            return {"live": False, "approvals": []}
        live = self.accepting(run_id)
        return {
            "live": live,
            # 深拷贝防止调用方修改返回值时污染内存中真正等待的审批参数。
            "approvals": [deepcopy(r.payload) for r in run.records.values() if r.ready],
        }

    async def ask(self, run_id, call, timeout_seconds):
        """登记并发布一条审批，再在锁外等待决定。

        返回 True/False；Run 不再接受审批或等待被取消时抛 CancelledError。
        关键分界：锁内完成登记和发布，锁外等待用户。若持锁等待 Future，
        decide 就拿不到锁，也就永远无法设置 Future 的结果。
        """
        async with self.lock:
            run = self.runs.get(run_id)
            # 判断能否发送审批请求
            if run is None or not self.accepting(run_id):
                raise asyncio.CancelledError
            frozen = deepcopy(call)
            # 用固定键顺序和紧凑分隔符生成稳定文本：参数字典的插入顺序变化
            # 不会改变证据。SHA256 用于核对名称/参数，不是加密或权限凭证。
            evidence = json.dumps(
                {"name": frozen["name"], "args": frozen.get("args", {})},
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            approval_id = uuid4().hex
            # approval_id 标识本次审批；tool_call_id 用于关联模型的工具调用。
            # 二者职责不同，不能仅用可能重复的工具调用 ID 管理审批生命周期。
            payload = {
                "approval_id": approval_id,
                "run_id": run_id,
                "tool_call_id": frozen.get("id"),
                "tool_name": frozen["name"],
                "args": frozen.get("args", {}),
                "fingerprint": hashlib.sha256(evidence.encode()).hexdigest(),
                "status": "pending",
            }
            record = _Record(payload, self.loop.create_future())
            # create_future 只创建结果容器，不会创建任务或执行工具。
            run.records[approval_id] = record
            try:
                # 先提交待审批记录，再供前端展示；等待时不占数据库 Session。
                await self.set_status(run_id, RunStatus.WAITING_APPROVAL)
                await self.bridge.publish(run_id, "approval", deepcopy(payload))
                record.deadline = self.loop.time() + timeout_seconds
                record.ready = True
            except BaseException:
                # 也包含 CancelledError：登记未完成时删除半成品，并原样向上抛。
                # 发布失败不会越过审批执行工具；Run 后续状态由执行层处理。
                run.records.pop(approval_id, None)
                raise
        try:
            # wait 的超时或取消不会取消共享 Future，终态仍在审批锁内提交。
            await asyncio.wait(
                {record.future}, timeout=record.deadline - self.loop.time()
            )
            if not record.future.done():
                async with self.lock:
                    if not self.accepting(run_id):
                        raise asyncio.CancelledError
                    # 截止前已经取得锁的决定可能仍在发布，取得锁后重新核对。
                    if not record.future.done():
                        await self._resolve(
                            run_id, run, record, "reject", reason="timeout"
                        )
            return record.future.result()
        finally:
            # 正常批准/拒绝也会走这里，但已决定的记录不会被改成 cancelled。
            # await_drained 保证清理协程被排空，并不负责销毁 Gateway 事件循环。
            await await_drained(self._abandon(run_id, approval_id))

    async def _abandon(self, run_id, approval_id):
        """等待退出时取消尚未决定的审批；已完成的决定保持不变。

        与 decide 使用同一把锁，避免用户决定和取消同时修改 Future。
        若 close_run 已移除集合，说明整轮清理已接管，此处无需重复处理。
        """
        async with self.lock:
            run = self.runs.get(run_id)
            record = run.records.get(approval_id) if run else None
            if record is not None and record.decision is None:
                record.payload["status"] = "cancelled"
                record.future.cancel()
                await self.bridge.publish(run_id, "approval", deepcopy(record.payload))

    async def decide(self, run_id, user_id, approval_id, decision, fingerprint):
        """接收已认证用户的决定，先发布结果，再唤醒原工具调用。

        路由已将 decision 限定为 approve/reject，并检查 Cookie、CSRF、归属；
        服务层仍核对 owner、活跃状态、审批 ID 和参数证据。
        仅在本进程仍持有活跃 Run 时，同一决定可重试；相反决定产生冲突。
        """
        async with self.lock:
            run = self.runs.get(run_id)
            if run is None or run.user_id != user_id or not self.accepting(run_id):
                raise ApprovalConflict("执行已结束或审批已失效")
            record = run.records.get(approval_id)
            if record is None or record.payload["status"] == "cancelled":
                raise ApprovalConflict("审批不存在或已失效")
            if fingerprint != record.payload["fingerprint"]:
                # 这里只核对证据，不接受客户端提交新的工具名或参数替换原调用。
                raise ApprovalConflict("工具参数证据不匹配，请刷新审批卡片")
            if record.decision is not None:
                if record.decision != decision:
                    raise ApprovalConflict("该审批已经作出其他决定")
                return deepcopy(record.payload)  # 相同决定重试不唤醒第二次。
            # 即使超时协程还在等锁，过期请求也不能取得批准。
            if self.loop.time() >= record.deadline:
                raise ApprovalConflict("审批等待已超时")
            return await self._resolve(run_id, run, record, decision)

    async def _resolve(self, run_id, run, record, decision, *, reason=None):
        """在审批锁内提交用户决定或超时拒绝，发布事件后才唤醒工具。"""
        payload = {
            **record.payload,
            "status": "approved" if decision == "approve" else "rejected",
        }
        if reason is not None:
            payload["reason"] = reason
        await self.bridge.publish(run_id, "approval", payload)
        # 仍有其他工具等待时保留 waiting_approval。
        if not any(
            r is not record and r.payload["status"] == "pending"
            for r in run.records.values()
        ):
            await self.set_status(run_id, RunStatus.RUNNING)
        record.payload = payload
        record.decision = decision
        record.future.set_result(decision == "approve")
        return deepcopy(payload)

    async def close_run(self, run_id):
        """Run 结束时释放内存记录，并唤醒所有仍在等待的调用。

        cancel Future 后，异步等待者收到取消；同步入口也会通过 receipt
        收到取消并转换控制信号。此方法可重复调用，已移除的 Run 无需再清理。
        它不关闭 Gateway 循环，也不保证能够中断已经开始执行的工具副作用。
        """
        # Run 清理时解除所有未完成通知，避免同步等待线程泄漏；记录随活跃执行
        # 释放，历史展示从事件数据库恢复，不无限保留内存审批字典。
        async with self.lock:
            run = self.runs.pop(run_id, None)
            if run:
                for record in run.records.values():
                    if not record.future.done():
                        record.future.cancel()
