"""真实 SQLite、Cookie、主图和文件工具；审批前不得产生写入副作用。

用脚本模型替代在线模型，但通过真实 HTTP 决策接口和实际文件确认执行边界。
"""

import asyncio
from pathlib import Path

from langchain_core.messages import AIMessage
import pytest

from test_auth import setup, browser, account, ToolAwareFakeModel
from mini_deerflow.sandbox.workspace import identity_key


def ai(name=None, args=None, ident="call"):
    return AIMessage(
        content="done" if not name else "",
        tool_calls=[]
        if not name
        else [{"name": name, "args": args, "id": ident, "type": "tool_call"}],
        usage_metadata={"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
    )


async def pending(app, run_id, count=1):
    async def wait():
        while True:
            snapshot = app.state.run_manager.approvals.snapshot(
                run_id, (await app.state.run_manager.get_run(run_id)).user_id
            )
            waiting = [a for a in snapshot["approvals"] if a["status"] == "pending"]
            if len(waiting) == count:
                return waiting
            if not app.state.run_manager.is_run_active(run_id):
                raise AssertionError(
                    f"Run 在请求审批前结束：{await app.state.run_manager.get_run(run_id)}"
                )
            await asyncio.sleep(0.01)

    return await asyncio.wait_for(wait(), 10)


async def finish(app):
    await asyncio.wait_for(
        asyncio.gather(*list(app.state.run_manager._tasks.values())), 10
    )


def workspace(config, user_id, thread_id):
    return (
        Path(config.sandbox.base_dir)
        / "users"
        / identity_key(user_id)
        / "threads"
        / identity_key(thread_id)
        / "user-data"
        / "workspace"
    )


@pytest.mark.parametrize("decision", ["approve", "reject", "auto"])
def test_actual_write_only_after_exact_owner_decision(monkeypatch, tmp_path, decision):
    gateway, config = setup(monkeypatch, tmp_path)
    path = "/mnt/user-data/workspace/a.txt"
    model = ToolAwareFakeModel(
        responses=[
            ai("read_file", {"path": path}, "read"),
            ai(
                "write_file", {"path": path, "content": "-new", "append": True}, "write"
            ),
            ai(),
        ]
    )
    monkeypatch.setattr(gateway, "create_chat_model", lambda **_: model)

    async def run():
        app = gateway.create_app()
        async with gateway.lifespan(app), browser(app) as client, browser(app) as other:
            user = await account(client)
            await account(other, "other@example.com")
            thread_id = (await client.post("/api/threads", json={})).json()["id"]
            file = workspace(config, user["id"], thread_id) / "a.txt"
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("old", encoding="utf-8")
            result = await client.post(
                f"/api/threads/{thread_id}/runs",
                json={
                    "message": "追加文件",
                    "approval_mode": "auto" if decision == "auto" else "request",
                },
            )
            assert result.status_code == 202, result.text
            rid = result.json()["run_id"]
            if decision != "auto":
                approval = (await pending(app, rid))[0]
                assert (
                    approval["tool_name"] == "write_file"
                )  # 只读 read_file 已先执行。
                assert file.read_text(encoding="utf-8") == "old"
                assert (await client.get(f"/api/runs/{rid}")).json()[
                    "status"
                ] == "waiting_approval"
                detail = (await client.get(f"/api/threads/{thread_id}")).json()[
                    "messages"
                ][-1]
                assert detail["live"] and not detail.get("interrupted")
                assert not any(e["event"] == "end" for e in detail["storedEvents"])
                assert (
                    await client.post(
                        f"/api/threads/{thread_id}/runs", json={"message": "并发覆盖"}
                    )
                ).status_code == 409
                url = f"/api/runs/{rid}/approvals/{approval['approval_id']}"
                body = {"decision": decision, "fingerprint": approval["fingerprint"]}
                assert (await other.post(url, json=body)).status_code == 404
                assert (
                    await other.get(f"/api/runs/{rid}/approvals")
                ).status_code == 404
                assert (
                    await client.post(url, json={**body, "fingerprint": "0" * 64})
                ).status_code == 409
                assert file.read_text(encoding="utf-8") == "old"
                replies = await asyncio.gather(
                    client.post(url, json=body), client.post(url, json=body)
                )
                assert any(r.status_code == 200 for r in replies)
                assert all(r.status_code in {200, 409} for r in replies)
            await finish(app)
            assert file.read_text(encoding="utf-8") == (
                "old" if decision == "reject" else "old-new"
            )
            assert (await client.get(f"/api/runs/{rid}")).json()[
                "status"
            ] == "completed"
            history = await app.state.conversation_store.history(rid)
            approvals = [e for e in history if e["event"] == "approval"]
            assert bool(approvals) == (decision != "auto")
            usage = next(
                e["data"]["token_usage"]
                for e in reversed(history)
                if e["event"] == "status" and e["data"].get("status") == "completed"
            )
            assert usage["total_tokens"] == 15  # 等待前后不重建预算或重复计费。
            assert (
                len(
                    [
                        e
                        for e in history
                        if e["event"] == "tool"
                        and e["data"].get("name") == "write_file"
                    ]
                )
                == 1
            )

    asyncio.run(run())


@pytest.mark.parametrize("queued_decision", [False, True])
def test_timeout_rejects_write_and_late_approval(monkeypatch, tmp_path, queued_decision):
    gateway, config = setup(monkeypatch, tmp_path)
    model = ToolAwareFakeModel(
        responses=[
            ai(
                "write_file",
                {"path": "/mnt/user-data/workspace/a.txt", "content": "never"},
            ),
            ai(),
        ]
    )
    monkeypatch.setattr(gateway, "create_chat_model", lambda **_: model)

    async def run():
        app = gateway.create_app()
        async with gateway.lifespan(app), browser(app) as client:
            # 启动后修改配置，验证新 Run 从选图边界取得超时。
            config.tool_approval.timeout_seconds = 0.5
            user = await account(client)
            tid = (await client.post("/api/threads", json={})).json()["id"]
            created = await client.post(
                f"/api/threads/{tid}/runs", json={"message": "创建文件"}
            )
            assert created.status_code == 202, created.text
            rid = created.json()["run_id"]
            approval = (await pending(app, rid))[0]
            url = f"/api/runs/{rid}/approvals/{approval['approval_id']}"
            body = {"decision": "approve", "fingerprint": approval["fingerprint"]}
            if queued_decision:
                service = app.state.run_manager.approvals
                record = service.runs[rid].records[approval["approval_id"]]
                deciding = asyncio.Event()
                decide = service.decide

                async def observed_decide(*args):
                    deciding.set()
                    return await decide(*args)

                monkeypatch.setattr(service, "decide", observed_decide)
                # 让 HTTP 决定先排队抢锁，释放时已经超过截止时间。
                async with service.lock:
                    approval_request = asyncio.create_task(client.post(url, json=body))
                    await asyncio.wait_for(deciding.wait(), 2)
                    await asyncio.sleep(record.deadline - service.loop.time() + 0.05)
                late = await approval_request
                assert late.status_code == 409
                assert late.json()["detail"] == "审批等待已超时"
            await finish(app)
            assert (
                await app.state.run_manager.get_run(rid)
            ).status.value == "completed"
            history = await app.state.conversation_store.history(rid)
            decisions = [e["data"] for e in history if e["event"] == "approval"]
            assert [row["status"] for row in decisions] == ["pending", "rejected"]
            assert decisions[-1]["reason"] == "timeout"
            late = await client.post(url, json=body)
            assert late.status_code == 409
            assert not (workspace(config, user["id"], tid) / "a.txt").exists()

    asyncio.run(run())


@pytest.mark.parametrize("ending", ["cancel", "shutdown"])
def test_waiting_approval_cancel_and_shutdown_do_not_write(
    monkeypatch, tmp_path, ending
):
    gateway, config = setup(monkeypatch, tmp_path)
    model = ToolAwareFakeModel(
        responses=[
            ai(
                "write_file",
                {"path": "/mnt/user-data/workspace/a.txt", "content": "never"},
            ),
            ai(),
        ]
    )
    monkeypatch.setattr(gateway, "create_chat_model", lambda **_: model)

    async def run():
        app = gateway.create_app()
        async with gateway.lifespan(app), browser(app) as client:
            user = await account(client)
            tid = (await client.post("/api/threads", json={})).json()["id"]
            rid = (
                await client.post(
                    f"/api/threads/{tid}/runs", json={"message": "创建文件"}
                )
            ).json()["run_id"]
            approval = (await pending(app, rid))[0]
            if ending == "cancel":
                assert (await client.delete(f"/api/runs/{rid}")).status_code == 200
            else:
                await asyncio.wait_for(app.state.run_manager.aclose(), 5)
            assert (
                await app.state.run_manager.get_run(rid)
            ).status.value == "cancelled"
            assert not (workspace(config, user["id"], tid) / "a.txt").exists()
            assert not app.state.run_manager.approvals.runs
            response = await client.post(
                f"/api/runs/{rid}/approvals/{approval['approval_id']}",
                json={"decision": "approve", "fingerprint": approval["fingerprint"]},
            )
            assert response.status_code == 409

    asyncio.run(run())


def test_multiple_pending_tools_and_child_is_not_reviewed(monkeypatch, tmp_path):
    gateway, config = setup(monkeypatch, tmp_path)
    writes = [
        {
            "name": "write_file",
            "args": {"path": f"/mnt/user-data/workspace/{n}.txt", "content": n},
            "id": n,
            "type": "tool_call",
        }
        for n in ("a", "b")
    ]
    model = ToolAwareFakeModel(
        responses=[AIMessage(content="", tool_calls=writes), ai()]
    )
    monkeypatch.setattr(gateway, "create_chat_model", lambda **_: model)

    async def run():
        app = gateway.create_app()
        async with gateway.lifespan(app), browser(app) as client:
            await account(client)
            tid = (await client.post("/api/threads", json={})).json()["id"]
            rid = (
                await client.post(
                    f"/api/threads/{tid}/runs", json={"message": "创建两份"}
                )
            ).json()["run_id"]
            approvals = await pending(app, rid, 2)
            for index, a in enumerate(approvals):
                assert (
                    await client.post(
                        f"/api/runs/{rid}/approvals/{a['approval_id']}",
                        json={"decision": "approve", "fingerprint": a["fingerprint"]},
                    )
                ).status_code == 200
                if index == 0:
                    assert (
                        await app.state.run_manager.get_run(rid)
                    ).status.value == "waiting_approval"
            await finish(app)
        parent = ToolAwareFakeModel(
            responses=[ai("task", {"prompt": "创建 c.txt"}), ai()]
        )
        child = ToolAwareFakeModel(
            responses=[
                ai(
                    "write_file",
                    {"path": "/mnt/user-data/workspace/c.txt", "content": "child"},
                ),
                ai(),
            ]
        )
        models = iter([parent, child])
        monkeypatch.setattr(gateway, "create_chat_model", lambda **_: next(models))
        app = gateway.create_app()
        async with gateway.lifespan(app), browser(app) as client:
            response = await client.post(
                "/api/auth/login",
                json={"email": "alice@example.com", "password": "correct-password-123"},
            )
            assert response.status_code == 200
            client.headers["X-CSRF-Token"] = client.cookies["csrf_token"]
            uid = response.json()["id"]
            tid = (await client.post("/api/threads", json={})).json()["id"]
            rid = (
                await client.post(
                    f"/api/threads/{tid}/runs", json={"message": "委派写入"}
                )
            ).json()["run_id"]
            await finish(app)
            assert (workspace(config, uid, tid) / "c.txt").read_text(
                encoding="utf-8"
            ) == "child"
            assert not [
                e
                for e in await app.state.conversation_store.history(rid)
                if e["event"] == "approval"
            ]

    asyncio.run(run())
