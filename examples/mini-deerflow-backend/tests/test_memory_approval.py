"""同时开启长期记忆和主工具审批，验证入队不会越过工具执行边界。"""

import asyncio
from pathlib import Path

from test_auth import setup, browser, account, ToolAwareFakeModel
from test_long_term_memory import Extractor
from test_tool_approval import ai, pending, finish, workspace


def test_memory_and_tool_approval_coexist(monkeypatch, tmp_path):
    gateway, config = setup(monkeypatch, tmp_path)
    config.memory.enabled = True
    config.memory.backend_config.debounce_seconds = 30
    extractor = Extractor()
    lead = ToolAwareFakeModel(
        responses=[
            ai(
                "write_file",
                {"path": "/mnt/user-data/workspace/a.txt", "content": "APPROVED_BODY"},
            ),
            ai(),
        ]
    )
    monkeypatch.setattr(
        gateway,
        "create_chat_model",
        lambda **options: extractor if "timeout" in options else lead,
    )

    async def run():
        app = gateway.create_app()
        async with gateway.lifespan(app), browser(app) as client:
            user = await account(client)
            tid = (await client.post("/api/threads", json={})).json()["id"]
            response = await client.post(
                f"/api/threads/{tid}/runs", json={"message": "解释时请举例，并创建文件"}
            )
            assert response.status_code == 202
            rid = response.json()["run_id"]
            approval = (await pending(app, rid))[0]
            target = workspace(config, user["id"], tid) / "a.txt"
            assert not target.exists()
            assert not extractor.calls
            decision = await client.post(
                f"/api/runs/{rid}/approvals/{approval['approval_id']}",
                json={"decision": "approve", "fingerprint": approval["fingerprint"]},
            )
            assert decision.status_code == 200
            await finish(app)
            assert target.read_text(encoding="utf-8") == "APPROVED_BODY"
            manager = app.state.memory_manager
        # 服务关闭时完成提取，素材不包含已执行工具的参数或结果正文。
        assert manager._closed
        files = list((Path(config.sandbox.base_dir) / "users").rglob("*.md"))
        assert any("asyncio" in path.read_text(encoding="utf-8") for path in files)
        assert extractor.calls
        assert all("APPROVED_BODY" not in call[-1].content for call in extractor.calls)

    asyncio.run(run())
