"""生产 DeerMem 快照的真实文件、检索、更新与 Gateway 闭环，全部离线。

脚本模型返回生产结构化提案，不返回上一版 summary/facts 整库替换 JSON。
不访问在线模型或下载 tokenizer；中文检索用生产可选分词能力，基础用例使用英文。
"""

import asyncio
from copy import deepcopy
import json
from threading import Event
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver

from mini_deerflow.agents import make_lead_agent
from mini_deerflow.config import AppConfig
from mini_deerflow.memory.config import MemoryConfig
from mini_deerflow.memory.local import LocalMemoryManager
from mini_deerflow.memory.messages import MEMORY_MARKER, capture
from mini_deerflow.memory.migration import migrate_user
from mini_deerflow.memory.summarization_hook import MemoryFlushHook
from mini_deerflow.middleware.summarization import SummarizationMiddleware
from mini_deerflow.memory.vendor.deermem.core.paths import (
    DEFAULT_AGENT_BUCKET,
    fact_file_path,
    memory_file_path,
)
from mini_deerflow.memory.vendor.deermem.core.storage import (
    MemoryManifestRevisionConflict,
)
from test_create_agent import ToolAwareFakeModel


def proposal(content="Prefers detailed asyncio examples", **changes):
    """默认是明确、持久、描述性的用户偏好；测试逐项改变门禁标签。"""
    fact = {
        "content": content,
        "category": "preference",
        "confidence": 0.9,
        "scope": "user",
        "durability": "durable",
        "authority": "descriptive",
    }
    fact.update(changes)
    return fact


class Extractor:
    """固定生产提案，也可用 gate 模拟真正尚未结束的同步模型调用。"""

    def __init__(self, *, fail=False, gate=None, response=None):
        self.calls = []
        self.fail, self.gate, self.response = fail, gate, response
        self.started = Event()

    def with_config(self, **kwargs):
        return self

    def invoke(self, messages, **kwargs):
        self.calls.append(messages)
        self.started.set()
        if self.gate:
            assert self.gate.wait(10)
        value = {
            "user": {},
            "history": {},
            "newFacts": [proposal()],
            "factsToRemove": [],
        }
        if self.response is not None:
            value.update(self.response)
        return AIMessage(content="invalid JSON" if self.fail else json.dumps(value))


def pair(text="I always prefer detailed asyncio examples", suffix=""):
    return [
        HumanMessage(content=text, id="h" + suffix),
        AIMessage(
            content="I will explain asyncio with concrete examples and steps.",
            id="a" + suffix,
        ),
    ]


def settings(**backend):
    return MemoryConfig(
        backend_config={
            "token_counting": "char",
            "debounce_seconds": 30,
            "max_wait_seconds": 30,
            "fact_dedup_enabled": True,
            "watermark_max_keys": 16,
            **backend,
        }
    )


def service(root, model=None, **backend):
    manager = LocalMemoryManager(root, settings(**backend), model or Extractor())
    manager.start()
    return manager


def drain(manager):
    assert manager.backend.shutdown_flush(15)


def test_host_model_options_and_obsolete_config_are_explicit():
    host = AppConfig().model
    dedicated = MemoryConfig(
        backend_config={"model": {"provider": "custom", "model": "memory-only"}}
    )
    options = dedicated.extraction_model_options(host)
    assert options["model"] == "memory-only" and options["provider"] == "custom"
    assert options["timeout"] == 60
    assert MemoryConfig().extraction_model_options(host)["model"] == host.model
    with pytest.raises(ValueError):
        MemoryConfig(max_input_chars=12000)  # 旧近似策略不能静默混入生产后端。


def test_filter_drops_all_tool_intent_and_hidden_framework_data():
    messages = [
        *pair(),
        AIMessage(
            content="intent", tool_calls=[{"id": "x", "name": "add", "args": {}}]
        ),
        AIMessage(content="raw", additional_kwargs={"tool_calls": [{"x": 1}]}),
        AIMessage(
            content="invalid",
            invalid_tool_calls=[
                {"id": "bad", "name": "x", "args": "{", "error": "parse"}
            ],
        ),
        ToolMessage(content="TOOL_BODY", tool_call_id="x"),
        HumanMessage(content="hidden memory", additional_kwargs={MEMORY_MARKER: True}),
    ]
    assert len(capture(messages)) == 2
    assert capture([pair()[0]]) == []


def test_real_markdown_storage_fts_crud_and_reopen(tmp_path):
    manager = service(tmp_path)
    try:
        _, first = manager.create_fact(
            "u", "Python asyncio examples", category="preference", confidence=0.9
        )
        _, second = manager.create_fact(
            "u", "Python background", category="context", confidence=0.8
        )
        document = manager.get_memory("u")
        path = memory_file_path(manager.backend._config, user_id="u")
        manifest = json.loads(path.read_text(encoding="utf-8"))
        assert manifest["version"] == "2.0"
        assert "facts" not in manifest and "factIndex" not in manifest
        fact_path = fact_file_path(path, first, agent_name=DEFAULT_AGENT_BUCKET)
        assert fact_path.exists() and fact_path.read_text(encoding="utf-8").startswith(
            "---"
        )
        assert len(document["facts"]) == 2
        assert (
            manager.search("Python", user_id="u", category="context", top_k=1)[0]["id"]
            == second
        )
        assert not manager.search("Python", user_id="other")
        old_revision = next(f for f in document["facts"] if f["id"] == first)[
            "revision"
        ]
        manager.update_fact("u", first, content="Rust tokio examples")
        assert manager.search("tokio", user_id="u")[0]["id"] == first
        assert not manager.search("asyncio", user_id="u")
        assert (
            next(f for f in manager.get_memory("u")["facts"] if f["id"] == first)[
                "revision"
            ]
            > old_revision
        )
        manager.delete_fact("u", second)
        assert len(manager.get_memory("u")["facts"]) == 1
    finally:
        manager.close()
    reopened = service(tmp_path)
    try:
        assert reopened.search("tokio", user_id="u")[0]["id"] == first
        assert list((tmp_path / ".retrieval").glob("*"))
    finally:
        reopened.close()


def test_extraction_gates_replacement_watermark_and_retry(tmp_path):
    model = Extractor()
    manager = service(tmp_path, model)
    try:
        manager.add("t", pair(), user_id="u")
        drain(manager)
        old = manager.get_memory("u")["facts"][0]
        manager.add("t", pair(), user_id="u")
        drain(manager)
        assert len(model.calls) == 1
        # 临时线程约束、事务授权和低置信度不能成为长期用户事实。
        model.response = {
            "newFacts": [
                proposal("temporary", scope="thread"),
                proposal("permission", authority="transactional"),
                proposal("uncertain", confidence=0.1),
                proposal("percentage", confidence=90),
            ]
        }
        manager.add(
            "t", pair("New message with explicit preferences", "2"), user_id="u"
        )
        drain(manager)
        assert [f["id"] for f in manager.get_memory("u")["facts"]] == [old["id"]]
        # 替代事实不合格时不能先删掉旧事实。
        model.response = {
            "newFacts": [proposal("bad replacement", confidence=0.1)],
            "factsToRemove": [
                {
                    "id": old["id"],
                    "scope": "user",
                    "reason": "explicit correction",
                    "replacementFactIndex": 0,
                }
            ],
        }
        latest = pair("Actually I prefer concise explanations from now on", "3")
        manager.add("t", latest, user_id="u")
        drain(manager)
        assert manager.get_memory("u")["facts"][0]["id"] == old["id"]
        # 门禁拒绝可以是成功的无变更批次；解析/提交失败才不能推进水位。
        failed = pair("Actually use concise explanations in future", "4")
        model.fail = True
        manager.add("t", failed, user_id="u")
        drain(manager)
        attempts = len(model.calls)
        model.fail = False
        model.response["newFacts"] = [
            proposal("Prefers concise explanations", confidence=0.95)
        ]
        manager.add("t", failed, user_id="u")
        drain(manager)
        assert len(model.calls) == attempts + 1
        facts = manager.get_memory("u")["facts"]
        assert len(facts) == 1 and facts[0]["content"] == "Prefers concise explanations"
        assert facts[0]["id"] != old["id"]
    finally:
        manager.close()


def test_index_failure_fallback_rebuild_and_peer_freshness(tmp_path, monkeypatch):
    first = service(tmp_path)
    second = service(tmp_path)
    try:
        first.create_fact("u", "unique Python fact", confidence=0.9)
        assert second.search("Python", user_id="u")
        # 第二个实例已暖索引，再由第一个实例修改；签名变化使下一次检索刷新。
        fact = first.get_memory("u")["facts"][0]
        first.update_fact("u", fact["id"], content="unique Rust fact")
        assert second.search("Rust", user_id="u")[0]["id"] == fact["id"]
        storage = first.backend._storage
        with monkeypatch.context() as patch:
            patch.setattr(
                storage,
                "search_facts",
                lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline index")),
            )
            assert first.search("Rust", user_id="u")[0]["id"] == fact["id"]
        assert first.rebuild_index()
        assert first.search("Rust", user_id="u")
    finally:
        first.close()
        second.close()


def test_revision_conflict_is_recomputed_and_fact_preconditions_hold(
    tmp_path, monkeypatch
):
    manager = service(tmp_path)
    try:
        store = manager.backend._storage
        original = store.apply_changes
        count = [0]

        def race(changes, **scope):
            count[0] += 1
            if count[0] == 1:
                raise MemoryManifestRevisionConflict("simulated peer commit")
            return original(changes, **scope)

        monkeypatch.setattr(store, "apply_changes", race)
        manager.add("t", pair(), user_id="u")
        drain(manager)
        assert count[0] == 2
        assert len(manager.get_memory("u")["facts"]) == 1
        fact = deepcopy(manager.get_memory("u")["facts"][0])
        manager.update_fact("u", fact["id"], content="new version")
        from mini_deerflow.memory.vendor.deermem.core.storage import (
            MemoryFactRevisionConflict,
        )

        with pytest.raises(MemoryFactRevisionConflict):
            original(
                {"upserts": [fact], "upsertRevisions": {fact["id"]: fact["revision"]}},
                agent_name=DEFAULT_AGENT_BUCKET,
                user_id="u",
            )
    finally:
        manager.close()


def test_transaction_journal_rolls_back_interrupted_fact_write(tmp_path, monkeypatch):
    from mini_deerflow.memory.vendor.deermem.core import storage as module

    manager = service(tmp_path)
    try:
        _, ident = manager.create_fact(
            "u", "original asyncio preference", confidence=0.9
        )
        path = memory_file_path(manager.backend._config, user_id="u")
        original = module._atomic_write

        def interrupted(target, raw):
            if target == path:
                raise OSError("simulated failure after fact, before manifest")
            return original(target, raw)

        with monkeypatch.context() as patch:
            patch.setattr(module, "_atomic_write", interrupted)
            with pytest.raises(OSError):
                manager.update_fact("u", ident, content="partial replacement")
        # 读前恢复 prepared 日志，旧 manifest 与旧事实同时恢复。
        current = manager.reload("u")
        assert current["facts"][0]["content"] == "original asyncio preference"
        assert not (path.parent / ".memory.journal.json").exists()
    finally:
        manager.close()


def test_capacity_reinforcement_and_consolidation_use_native_apply(tmp_path):
    manager = service(
        tmp_path,
        max_facts=10,
        fact_eviction_policy="hybrid-v1",
        consolidation_enabled=True,
        consolidation_min_facts=3,
    )
    try:
        _, first = manager.create_fact(
            "u", "Python background", category="context", confidence=0.8
        )
        _, second = manager.create_fact(
            "u", "asyncio background", category="context", confidence=0.8
        )
        _, third = manager.create_fact(
            "u", "LangGraph background", category="context", confidence=0.8
        )
        updater = manager.backend._updater

        def apply(data, signals=frozenset()):
            return updater._finalize_update(
                manager.get_memory("u"),
                json.dumps({"user": {}, "history": {}, "newFacts": [], **data}),
                "t",
                DEFAULT_AGENT_BUCKET,
                user_id="u",
                signals=signals,
            )

        assert apply(
            {
                "factsToReinforce": [
                    {"id": first, "scope": "user", "reason": "explicit confirmation"}
                ]
            },
            frozenset({"reinforcement"}),
        )
        assert (
            next(f for f in manager.get_memory("u")["facts"] if f["id"] == first)[
                "confirmationCount"
            ]
            == 1
        )
        assert apply(
            {
                "factsToConsolidate": [
                    {
                        "sourceIds": [first, second, third],
                        "consolidated": proposal(
                            "Python and asyncio background", category="context"
                        ),
                    }
                ]
            }
        )
        facts = manager.get_memory("u")["facts"]
        assert len(facts) == 1 and set(facts[0]["consolidatedFrom"]) == {
            first,
            second,
            third,
        }
        for index in range(12):
            manager.create_fact(
                "u", f"distinct fact number {index}", confidence=0.5 + index / 30
            )
        assert len(manager.get_memory("u")["facts"]) == 10
    finally:
        manager.close()


def test_staleness_apply_protects_corrections(tmp_path, monkeypatch):
    from datetime import datetime, timedelta

    manager = service(tmp_path, staleness_age_days=30)
    try:
        _, ordinary = manager.create_fact(
            "u", "old temporary interest", category="context", confidence=0.8
        )
        _, protected = manager.create_fact(
            "u", "durable correction", category="correction", confidence=0.95
        )
        snapshot = manager.get_memory("u")
        for fact in snapshot["facts"]:
            fact["expected_valid_days"] = 7
        manager.backend._storage.apply_changes(
            {"upserts": snapshot["facts"]},
            agent_name=DEFAULT_AGENT_BUCKET,
            user_id="u",
            expected_manifest_revision=snapshot["revision"],
        )
        current = manager.get_memory("u")
        # 生产仓库保护 createdAt 不可被定点更新改写，故推进审查时钟而非伪造时间。
        from mini_deerflow.memory.vendor.deermem.core import updater as module

        class FutureClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz) + timedelta(days=400)

        monkeypatch.setattr(module, "datetime", FutureClock)
        update = {
            "user": {},
            "history": {},
            "newFacts": [],
            "staleFactsToRemove": [
                {"id": ordinary, "reason": "expired"},
                {"id": protected, "reason": "must reject"},
            ],
        }
        assert manager.backend._updater._finalize_update(
            current, json.dumps(update), "t", DEFAULT_AGENT_BUCKET, user_id="u"
        )
        assert [f["id"] for f in manager.get_memory("u")["facts"]] == [protected]
    finally:
        manager.close()


def test_relevance_injection_freeze_and_disable(tmp_path):
    manager = service(
        tmp_path, retrieval_relevance_enabled=True, retrieval_relevance_weight=1.0
    )
    try:
        manager.create_fact("u", "Rust tokio runtime", confidence=0.9)
        manager.create_fact("u", "Python asyncio examples", confidence=0.8)
        assert (
            manager.search("asyncio", user_id="u")[0]["content"]
            == "Python asyncio examples"
        )
        saver = InMemorySaver()
        config = AppConfig()
        agent = make_lead_agent(
            ToolAwareFakeModel(responses=[AIMessage(content="I will give examples.")]),
            [],
            saver,
            config=config,
            memory_manager=manager,
        )
        cfg = {"configurable": {"thread_id": "new"}}
        context = {"user_id": "u", "thread_id": "new"}
        result = agent.invoke(
            {"messages": [HumanMessage(content="asyncio")]}, cfg, context=context
        )
        memories = [
            m for m in result["messages"] if m.additional_kwargs.get(MEMORY_MARKER)
        ]
        assert len(memories) == 1 and isinstance(memories[0], HumanMessage)
        assert "asyncio" in memories[0].content
        again = agent.invoke(
            {"messages": [HumanMessage(content="continue")]}, cfg, context=context
        )
        assert [
            m.id for m in again["messages"] if m.additional_kwargs.get(MEMORY_MARKER)
        ] == [memories[0].id]
        manager.config.injection_enabled = False
        disabled = agent.invoke(
            {"messages": [HumanMessage(content="now disabled")]}, cfg, context=context
        )
        assert disabled["memory_owner"] is None
        assert not any(
            m.additional_kwargs.get(MEMORY_MARKER) for m in disabled["messages"]
        )
        assert manager.search("asyncio", user_id="u")  # 关闭注入不是删除/关闭后端。
    finally:
        manager.close()


def test_queue_deadlines_and_emergency_do_not_replace_normal_tail(
    tmp_path, monkeypatch
):
    manager = service(tmp_path)
    queue = manager.backend._queue
    from mini_deerflow.memory.vendor.deermem.core import queue as module

    clock = [0.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(queue, "_schedule_timer", lambda *a: None)
    try:
        manager.add("t", pair(), user_id="u")
        clock[0] = 20
        manager.add("t", pair(), user_id="u")
        assert queue._items[0].due_at == 30
        manager.add("t", pair(), user_id="u", immediate=True)
        assert len(queue._items) == 2
        assert {item.bypass_watermark for item in queue._items} == {True, False}
    finally:
        # 恢复单调时钟再排空，避免测试时钟影响原生超时等待。
        monkeypatch.undo()
        manager.close()


def test_close_waits_for_inflight_and_rejects_new_admission(tmp_path):
    async def run():
        gate = Event()
        model = Extractor(gate=gate)
        manager = service(tmp_path, model)
        manager.add("t", pair(), user_id="u", immediate=True)
        assert await asyncio.to_thread(model.started.wait, 5)
        closing = asyncio.create_task(manager.aclose())
        await asyncio.sleep(0)
        assert not closing.done()
        gate.set()
        await asyncio.wait_for(closing, 15)
        assert manager._closed
        with pytest.raises(RuntimeError):
            manager.add("t", pair(), user_id="u")

    asyncio.run(run())


def test_summary_hook_captures_original_and_preserves_memory(tmp_path):
    manager = service(tmp_path)
    try:
        middleware = SummarizationMiddleware(
            ToolAwareFakeModel(responses=[AIMessage(content="摘要")]),
            trigger_tokens=1,
            keep_messages=2,
            memory_hook=MemoryFlushHook(manager),
        )
        memory = HumanMessage(
            content="冻结偏好", additional_kwargs={MEMORY_MARKER: True}
        )
        messages = [
            memory,
            *pair(),
            HumanMessage(content="最新问题"),
            AIMessage(content="最近回答"),
        ]
        update = asyncio.run(
            middleware.abefore_model(
                {"messages": messages},
                SimpleNamespace(context={"user_id": "u", "thread_id": "t"}),
            )
        )
        assert update is not None and memory in update["messages"]
        drain(manager)
        assert "asyncio" in manager.get_context("u")
    finally:
        manager.close()


def test_teaching_migration_backup_dryrun_and_idempotency(tmp_path):
    from mini_deerflow.sandbox.workspace import identity_key

    source = tmp_path / "users" / identity_key("u") / "memory" / "memory.json"
    source.parent.mkdir(parents=True)
    source.write_text(
        json.dumps(
            {
                "version": 1,
                "summary": "legacy profile",
                "facts": ["legacy asyncio preference"],
                "seen": {},
            }
        ),
        encoding="utf-8",
    )
    assert migrate_user(tmp_path, "u")["status"] == "planned"
    assert source.exists()
    with pytest.raises(ValueError, match="迁移"):
        service(tmp_path)
    assert migrate_user(tmp_path, "u", apply=True)["status"] == "migrated"
    assert json.loads(source.read_text(encoding="utf-8"))["version"] == "2.0"
    assert source.with_name("memory.teacher-v1.bak").exists()
    assert migrate_user(tmp_path, "u", apply=True)["status"] == "already_migrated"
    manager = service(tmp_path)
    try:
        assert manager.search("asyncio", user_id="u")
        assert "legacy profile" in manager.get_context("u")
    finally:
        manager.close()


def test_http_reopen_cross_user_memory_and_close(monkeypatch, tmp_path):
    from test_auth import setup, browser, account

    gateway, config = setup(monkeypatch, tmp_path)
    config.memory.enabled = True
    extractor = Extractor()
    monkeypatch.setattr(
        gateway,
        "create_chat_model",
        lambda **options: (
            extractor
            if "timeout" in options
            else ToolAwareFakeModel(
                responses=[
                    AIMessage(content="I will explain asyncio with examples and steps.")
                ]
            )
        ),
    )

    async def run():
        app = gateway.create_app()
        async with gateway.lifespan(app), browser(app) as client:
            await account(client)
            tid = (await client.post("/api/threads", json={})).json()["id"]
            response = await client.post(
                f"/api/threads/{tid}/runs",
                json={"message": "I always prefer detailed asyncio examples"},
            )
            assert response.status_code == 202
            await asyncio.gather(*list(app.state.run_manager._tasks.values()))
            service_instance = app.state.memory_manager
        assert service_instance._closed
        app = gateway.create_app()
        async with gateway.lifespan(app), browser(app) as client, browser(app) as bob:
            response = await client.post(
                "/api/auth/login",
                json={"email": "alice@example.com", "password": "correct-password-123"},
            )
            assert response.status_code == 200
            client.headers["X-CSRF-Token"] = client.cookies["csrf_token"]
            await account(bob, "bob@example.com")
            for current, expected in [(client, True), (bob, False)]:
                tid = (await current.post("/api/threads", json={})).json()["id"]
                response = await current.post(
                    f"/api/threads/{tid}/runs", json={"message": "asyncio"}
                )
                assert response.status_code == 202
                await asyncio.gather(*list(app.state.run_manager._tasks.values()))
                checkpoint = await app.state.checkpointer.aget_tuple(
                    {"configurable": {"thread_id": tid}}
                )
                memories = [
                    m
                    for m in checkpoint.checkpoint["channel_values"]["messages"]
                    if m.additional_kwargs.get(MEMORY_MARKER)
                ]
                assert bool(memories) is expected

    asyncio.run(run())
