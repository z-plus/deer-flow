"""实际 SQLite + HTTP + 假模型，验证无浏览器参与时消息也会持久化。"""

import asyncio
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage

from mini_deerflow.config import AppConfig


class Model(FakeMessagesListChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


async def authenticate(client, *, restart=False):
    endpoint = "login" if restart else "register"
    response = await client.post(
        f"/api/auth/{endpoint}",
        json={"email": "conversation@example.com", "password": "conversation-password"},
    )
    assert response.status_code in (200, 201)
    client.headers["X-CSRF-Token"] = client.cookies["csrf_token"]


def test_conversations_events_import_and_restart(monkeypatch):
    gateway = import_module("app.gateway.app")
    runtime = import_module(gateway.ReloadingAgentRuntime.__module__)
    model = Model(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "add",
                        "args": {"a": 2, "b": 3},
                        "id": "call-1",
                        "type": "tool_call",
                    }
                ],
            ),
            AIMessage(
                content="答案为 5",
                usage_metadata={
                    "input_tokens": 3,
                    "output_tokens": 2,
                    "total_tokens": 5,
                },
            ),
        ]
    )
    with TemporaryDirectory(
        prefix=".chat-", dir=Path(__file__).resolve().parents[3]
    ) as root:
        config = AppConfig(
            database={"backend": "sqlite", "sqlite_dir": root + "/sql"},
            sandbox={"base_dir": root + "/files"},
        )
        monkeypatch.setattr(
            gateway, "load_config", lambda: config.model_copy(deep=True)
        )
        monkeypatch.setattr(
            runtime, "load_config", lambda: config.model_copy(deep=True)
        )
        monkeypatch.setattr(gateway, "create_chat_model", lambda **kwargs: model)

        async def run():
            app = gateway.create_app()
            async with gateway.lifespan(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    await authenticate(client)
                    assert (await client.get("/api/threads")).json() == []
                    created = await client.post("/api/threads", json={})
                    assert created.status_code == 201
                    thread_id = created.json()["id"]
                    response = await client.post(
                        f"/api/threads/{thread_id}/runs", json={"message": "计算 2+3"}
                    )
                    assert response.status_code == 202
                    run_id = response.json()["run_id"]
                    # 没有订阅 SSE，后台执行依然把所有输出写到数据库。
                    await asyncio.gather(*list(app.state.run_manager._tasks.values()))
                    detail = (await client.get(f"/api/threads/{thread_id}")).json()
                    assert detail["title"] == "计算 2+3"
                    assert len(detail["messages"]) == 2
                    events = detail["messages"][-1]["storedEvents"]
                    assert any(e["event"] == "tool" for e in events)
                    completed = next(
                        e
                        for e in events
                        if e["event"] == "status" and e["data"]["status"] == "completed"
                    )
                    assert completed["data"]["final_content"] == "答案为 5"
                    assert completed["data"]["token_usage"]["total_tokens"] == 5
                    assert events[-1]["event"] == "end"
                    assert (
                        await client.get(f"/api/threads/{thread_id}?user_id=other")
                    ).status_code == 200  # query user_id 不能切换已认证身份。
                    assert (
                        await client.post(
                            f"/api/threads/{thread_id}/runs",
                            json={"message": "other", "user_id": "other"},
                        )
                    ).status_code == 422  # 请求体不再接受自报 user_id。
                    # 相同旧快照导入两次，不重复历史，也不覆盖已落库的轮次。
                    legacy = {
                        "conversations": [
                            {
                                "id": "legacy",
                                "title": "旧对话",
                                "messages": [
                                    {"role": "user", "content": "old"},
                                    {
                                        "role": "assistant",
                                        "content": "old answer",
                                        "status": "completed",
                                    },
                                ],
                            }
                        ]
                    }
                    assert (
                        await client.post("/api/threads/import", json=legacy)
                    ).status_code == 200
                    assert (
                        await client.post("/api/threads/import", json=legacy)
                    ).status_code == 200
                    assert (
                        len(
                            (await client.get("/api/threads/legacy")).json()["messages"]
                        )
                        == 2
                    )
                    duplicate = {
                        "conversations": [
                            {
                                "id": thread_id,
                                "title": "旧标题",
                                "messages": [
                                    {"role": "user", "content": "计算 2+3"},
                                    {
                                        "role": "assistant",
                                        "runId": run_id,
                                        "content": "答案为 5",
                                    },
                                ],
                            }
                        ]
                    }
                    assert (
                        await client.post("/api/threads/import", json=duplicate)
                    ).status_code == 200
                    assert (
                        len(
                            (await client.get(f"/api/threads/{thread_id}")).json()[
                                "messages"
                            ]
                        )
                        == 2
                    )
            # 新 Gateway 与新连接，从数据库恢复列表及事件，不依赖任何前端副本。
            app = gateway.create_app()
            async with gateway.lifespan(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    await authenticate(client, restart=True)
                    assert len((await client.get("/api/threads")).json()) == 2
                    detail = (await client.get(f"/api/threads/{thread_id}")).json()
                    assert detail["messages"][-1]["storedEvents"] == events
                    assert not detail["messages"][-1]["live"]
                    # 两个订阅者使用同一游标，各自收到余下记录，而非瓜分队列。
                    headers = {"Last-Event-ID": completed["id"]}
                    first = await client.post(
                        f"/api/runs/{run_id}/stream", headers=headers
                    )
                    second = await client.post(
                        f"/api/runs/{run_id}/stream", headers=headers
                    )
                    assert first.text == second.text
                    assert "event: end" in first.text

        asyncio.run(run())


def test_memory_mode_does_not_pretend_to_persist_conversations(monkeypatch):
    gateway = import_module("app.gateway.app")
    config = AppConfig()
    monkeypatch.setattr(gateway, "load_config", lambda: config)
    monkeypatch.setattr(
        gateway,
        "create_chat_model",
        lambda **kwargs: Model(responses=[AIMessage(content="ok")]),
    )

    async def run():
        app = gateway.create_app()
        async with gateway.lifespan(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                await authenticate(client)
                assert (await client.get("/api/threads")).status_code == 503

    asyncio.run(run())
