"""实际 SQLite + HTTP Cookie + 脚本模型，验证身份和资源边界。

没有在线模型。两个浏览器客户端分别注册账号，不能通过改 URL、JSON、query
或 SSE 游标读取/取消对方 Run；密码变更后旧 JWT 即使签名正确也必须拒绝。
"""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from importlib import import_module

import httpx
import jwt
from langchain_core.messages import AIMessage
from sqlalchemy import update

from mini_deerflow.config import AppConfig
from mini_deerflow.persistence.users import UserRow
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel


class ToolAwareFakeModel(FakeMessagesListChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


def setup(monkeypatch, tmp_path):
    gateway = import_module("app.gateway.app")
    runtime = import_module("mini_deerflow.runtime.agent_runtime")
    config = AppConfig(
        database={"backend": "sqlite", "sqlite_dir": str(tmp_path / "d")},
        sandbox={"base_dir": str(tmp_path / "w")},
    )
    monkeypatch.setattr(gateway, "load_config", lambda: config.model_copy(deep=True))
    monkeypatch.setattr(runtime, "load_config", lambda: config.model_copy(deep=True))
    monkeypatch.setattr(
        gateway,
        "create_chat_model",
        lambda **_: ToolAwareFakeModel(responses=[AIMessage(content="身份正确")]),
    )
    return gateway, config


@asynccontextmanager
async def browser(app):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        yield client


async def account(client, email="alice@example.com"):
    response = await client.post(
        "/api/auth/register", json={"email": email, "password": "correct-password-123"}
    )
    assert response.status_code == 201, response.text
    assert set(response.json()) == {"id", "email"}
    assert "HttpOnly" in response.headers.get_list("set-cookie")[0]
    client.headers["X-CSRF-Token"] = client.cookies["csrf_token"]
    return response.json()


def test_users_own_threads_runs_streams_and_context(monkeypatch, tmp_path):
    gateway, _ = setup(monkeypatch, tmp_path)

    async def run():
        app = gateway.create_app()
        async with gateway.lifespan(app), browser(app) as alice, browser(app) as bob:
            assert (await alice.get("/api/threads")).status_code == 401
            a = await account(alice)
            b = await account(bob, "bob@example.com")
            thread = (await alice.post("/api/threads", json={})).json()["id"]
            response = await alice.post(
                f"/api/threads/{thread}/runs", json={"message": "你好"}
            )
            assert response.status_code == 202, response.text
            rid = response.json()["run_id"]
            assert response.json()["user_id"] == a["id"]
            await asyncio.gather(*list(app.state.run_manager._tasks.values()))
            assert (await bob.get(f"/api/threads/{thread}")).status_code == 404
            assert (await bob.get(f"/api/runs/{rid}")).status_code == 404
            assert (await bob.delete(f"/api/runs/{rid}")).status_code == 404
            assert (await bob.post(f"/api/runs/{rid}/stream")).status_code == 404
            assert (
                await bob.post(
                    f"/api/threads/{thread}/stream", json={"message": "偷用"}
                )
            ).status_code == 403
            assert (
                await bob.post(
                    f"/api/threads/{thread}/runs",
                    json={"message": "伪造", "user_id": a["id"]},
                )
            ).status_code == 422
            assert (await bob.get(f"/api/threads?user_id={a['id']}")).json() == []
            assert (await alice.post(f"/api/runs/{rid}/stream")).status_code == 200
            checkpoint = await app.state.checkpointer.aget_tuple(
                {"configurable": {"thread_id": thread}}
            )
            # Agent 已真实跑过工作目录中间件，目录只包含已认证 UUID 的哈希归属。
            from mini_deerflow.sandbox.workspace import identity_key

            assert identity_key(a["id"]) in str(
                checkpoint.checkpoint["channel_values"]["thread_data"]
            )
            assert a["id"] != b["id"]
            # 旧快照不能伪造 runId 触发服务端读取别人的执行历史。
            imported = {
                "conversations": [
                    {
                        "id": "legacy-bob",
                        "title": "old",
                        "messages": [
                            {
                                "role": "assistant",
                                "runId": rid,
                                "storedEvents": [{"event": "private"}],
                                "content": "导入文本",
                            }
                        ],
                    }
                ]
            }
            assert (
                await bob.post("/api/threads/import", json=imported)
            ).status_code == 200
            restored = (await bob.get("/api/threads/legacy-bob")).json()["messages"][0]
            assert not restored.get("runId") and not restored.get("storedEvents")

    asyncio.run(run())


def test_cookie_csrf_origin_invalid_tokens_password_and_restart(monkeypatch, tmp_path):
    gateway, _ = setup(monkeypatch, tmp_path)

    async def run():
        app = gateway.create_app()
        async with gateway.lifespan(app), browser(app) as client:
            bad = await client.post(
                "/api/auth/login",
                json={"email": "alice@example.com", "password": "tiny"},
            )
            assert bad.status_code == 422 and "tiny" not in bad.text
            assert (
                await client.post(
                    "/api/auth/register",
                    headers={"Origin": "http://evil.example"},
                    json={
                        "email": "evil@example.com",
                        "password": "correct-password-123",
                    },
                )
            ).status_code == 403
            user = await account(client)
            old = client.cookies["access_token"]
            csrf = client.headers.pop("X-CSRF-Token")
            assert (await client.post("/api/threads", json={})).status_code == 403
            assert (
                await client.post(
                    "/api/threads", json={}, headers={"Authorization": "Bearer garbage"}
                )
            ).status_code == 403
            client.headers["X-CSRF-Token"] = csrf
            assert (
                await client.post("/api/threads", json={}, headers={"Origin": "null"})
            ).status_code == 403
            assert (
                await client.post(
                    "/api/auth/change-password",
                    json={
                        "current_password": "correct-password-123",
                        "new_password": "updated-password-456",
                    },
                )
            ).status_code == 200
            assert (await client.get("/api/auth/me")).status_code == 200
            async with browser(app) as replay:
                replay.cookies.set("access_token", old)
                assert (await replay.get("/api/auth/me")).status_code == 401
                expired = jwt.encode(
                    {
                        "sub": user["id"],
                        "ver": 1,
                        "iat": datetime.now(UTC) - timedelta(days=2),
                        "exp": datetime.now(UTC) - timedelta(days=1),
                    },
                    app.state.auth._secret,
                    algorithm="HS256",
                )
                replay.cookies.set("access_token", expired)
                assert (await replay.get("/api/auth/me")).status_code == 401
                replay.cookies.set(
                    "access_token",
                    jwt.encode(
                        {
                            "sub": user["id"],
                            "ver": 1,
                            "exp": datetime.now(UTC) + timedelta(days=1),
                            "iat": datetime.now(UTC),
                        },
                        "wrong-secret-that-is-long-enough-for-hs256",
                        algorithm="HS256",
                    ),
                )
                assert (await replay.get("/api/auth/me")).status_code == 401
            new_token = client.cookies["access_token"]
        # 新 Engine、新服务实例仍可验证未过期新令牌；账户和密钥均需持久化。
        app = gateway.create_app()
        async with gateway.lifespan(app), browser(app) as client:
            client.cookies.set("access_token", new_token)
            assert (await client.get("/api/auth/me")).json()["id"] == user["id"]
            async with app.state.user_store.sessions.begin() as session:
                await session.execute(
                    update(UserRow)
                    .where(UserRow.id == user["id"])
                    .values(disabled=True)
                )
            assert (await client.get("/api/auth/me")).status_code == 401

    asyncio.run(run())


def test_rate_limit_and_legacy_data_not_auto_claimed(monkeypatch, tmp_path):
    gateway, config = setup(monkeypatch, tmp_path)
    config.auth.login_attempts = 2

    async def run():
        app = gateway.create_app()
        async with gateway.lifespan(app), browser(app) as client:
            await app.state.conversation_store.create(
                "local-user", thread_id="old-local"
            )
            await account(client)
            assert (await client.get("/api/threads")).json() == []
            assert (await client.get("/api/threads/old-local")).status_code == 404
            body = {"email": "missing@example.com", "password": "correct-password-123"}
            assert (await client.post("/api/auth/login", json=body)).status_code == 401
            assert (await client.post("/api/auth/login", json=body)).status_code == 429

    asyncio.run(run())


def test_memory_checkpoint_thread_cannot_be_reused_by_other_user(monkeypatch, tmp_path):
    gateway, config = setup(monkeypatch, tmp_path)
    from mini_deerflow.persistence.config import DatabaseConfig

    config.database = DatabaseConfig(backend="memory")

    async def run():
        app = gateway.create_app()
        async with gateway.lifespan(app), browser(app) as alice, browser(app) as bob:
            await account(alice)
            await account(bob, "bob@example.com")
            assert (
                await alice.post(
                    "/api/threads/shared/runs", json={"message": "私有上下文"}
                )
            ).status_code == 202
            await asyncio.gather(*list(app.state.run_manager._tasks.values()))
            assert (
                await bob.post("/api/threads/shared/runs", json={"message": "读取上文"})
            ).status_code == 403

    asyncio.run(run())


def test_default_login_switch_and_original_local_user_data(monkeypatch, tmp_path):
    gateway, config = setup(monkeypatch, tmp_path)

    async def run():
        app = gateway.create_app()
        async with gateway.lifespan(app), browser(app) as client:
            assert (await client.get("/api/auth/options")).json()[
                "allow_default_login"
            ] is False
            assert (
                await client.post("/api/auth/default-login", json={})
            ).status_code == 403
            assert (await client.get("/api/auth/me")).status_code == 401

        config.auth.allow_default_login = True
        app = gateway.create_app()
        async with (
            gateway.lifespan(app),
            browser(app) as default,
            browser(app) as ordinary,
        ):
            await app.state.conversation_store.create(
                "local-user", thread_id="old-local"
            )
            assert (
                await default.post("/api/auth/default-login", json={"user_id": "other"})
            ).status_code == 422
            assert (
                await default.post(
                    "/api/auth/default-login",
                    json={},
                    headers={"Origin": "http://evil.example"},
                )
            ).status_code == 403
            response = await default.post("/api/auth/default-login", json={})
            assert response.status_code == 200
            assert response.json()["id"] == "local-user"
            default.headers["X-CSRF-Token"] = default.cookies["csrf_token"]
            assert (await default.get("/api/threads/old-local")).status_code == 200
            assert (
                await app.state.auth.users.get("local-user") is None
            )  # 不创建/迁移账号行。
            run = await default.post(
                "/api/threads/old-local/runs", json={"message": "继续旧会话"}
            )
            assert run.status_code == 202 and run.json()["user_id"] == "local-user"
            await asyncio.gather(*list(app.state.run_manager._tasks.values()))
            assert (
                await default.post(
                    "/api/auth/change-password",
                    json={"current_password": "123456", "new_password": "654321"},
                )
            ).status_code == 403
            await account(ordinary)
            assert (await ordinary.get("/api/threads/old-local")).status_code == 404
            # 模拟重启后开关变为 false，已有默认 JWT 也必须在新请求上被拒绝。
            app.state.auth.config.allow_default_login = False
            assert (await default.get("/api/auth/me")).status_code == 401

    asyncio.run(run())


def test_six_character_registration_login_and_password_change(monkeypatch, tmp_path):
    gateway, _ = setup(monkeypatch, tmp_path)

    async def run():
        app = gateway.create_app()
        async with gateway.lifespan(app), browser(app) as client:
            credentials = {"email": "six@example.com", "password": "12345"}
            assert (
                await client.post("/api/auth/register", json=credentials)
            ).status_code == 422
            credentials["password"] = "123456"
            assert (
                await client.post("/api/auth/register", json=credentials)
            ).status_code == 201
            client.headers["X-CSRF-Token"] = client.cookies["csrf_token"]
            assert (
                await client.post(
                    "/api/auth/change-password",
                    json={"current_password": "123456", "new_password": "54321"},
                )
            ).status_code == 422
            assert (
                await client.post(
                    "/api/auth/change-password",
                    json={"current_password": "123456", "new_password": "654321"},
                )
            ).status_code == 200
            assert (
                await client.post("/api/auth/login", json=credentials)
            ).status_code == 401
            credentials["password"] = "654321"
            assert (
                await client.post("/api/auth/login", json=credentials)
            ).status_code == 200

    asyncio.run(run())
