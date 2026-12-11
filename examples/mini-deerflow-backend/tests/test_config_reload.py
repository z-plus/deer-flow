"""缓存读取次数、修改检测以及每 Run 配置快照的确定性验证。"""

import asyncio
import os
import threading

import pytest
from pydantic import ValidationError

from mini_deerflow.config import AppConfig, load_config


def test_unchanged_file_uses_cache_and_returns_independent_copy(tmp_path, monkeypatch):
    import mini_deerflow.config as module

    source = tmp_path / "config.yaml"
    source.write_text("token_budget: {max_tokens: 1234}\n", encoding="utf-8")
    parse = module.yaml.safe_load
    calls = []

    def count(content):
        calls.append(content)
        return parse(content)

    monkeypatch.setattr(module.yaml, "safe_load", count)
    first = load_config(source)
    first.token_budget.max_tokens = 999
    assert load_config(source).token_budget.max_tokens == 1234
    assert len(calls) == 1


def test_mtime_change_including_rollback_reloads(tmp_path):
    source = tmp_path / "config.yaml"
    source.write_text("token_budget: {max_tokens: 1234}\n", encoding="utf-8")
    assert load_config(source).token_budget.max_tokens == 1234
    previous = source.stat()
    source.write_text("token_budget: {max_tokens: 5678}\n", encoding="utf-8")
    os.utime(source, ns=(previous.st_atime_ns, previous.st_mtime_ns - 1_000_000_000))
    assert load_config(source).token_budget.max_tokens == 5678


def test_invalid_edit_does_not_replace_valid_cache(tmp_path):
    source = tmp_path / "config.yaml"
    source.write_text("{}", encoding="utf-8")
    assert load_config(source).token_budget.max_tokens == 100000
    source.write_text("token_budget: {max_tokens: -1}", encoding="utf-8")
    with pytest.raises(ValidationError):
        load_config(source)
    with pytest.raises(ValidationError):
        load_config(source)
    source.write_text("token_budget: {max_tokens: 3456}", encoding="utf-8")
    assert load_config(source).token_budget.max_tokens == 3456


def test_new_run_uses_new_agent_existing_stream_keeps_snapshot(monkeypatch):
    from mini_deerflow.runtime import agent_runtime as module

    current = AppConfig()
    created = []

    class Agent:
        def __init__(self, tokens):
            self.tokens = tokens

        async def astream(self, *args, **kwargs):
            yield self.tokens
            yield self.tokens

        async def ainvoke(self, *args, **kwargs):
            return self.tokens

    def build(**kwargs):
        created.append(kwargs["config"])
        return Agent(kwargs["config"].token_budget.max_tokens)

    monkeypatch.setattr(module, "load_config", lambda: current.model_copy(deep=True))
    monkeypatch.setattr(module, "make_lead_agent", build)
    runtime = module.ReloadingAgentRuntime(
        config=current, model=object(), tools=[], checkpointer=None, agent=Agent(100000)
    )

    async def run():
        stream = runtime.astream({})
        assert await anext(stream) == 100000
        current.token_budget.max_tokens = 2345
        assert await runtime.ainvoke({}) == 2345
        assert await anext(stream) == 100000
        await stream.aclose()
        assert await runtime.ainvoke({}) == 2345

    asyncio.run(run())
    assert len(created) == 1


def test_infrastructure_edit_requires_restart(monkeypatch, caplog):
    from mini_deerflow.runtime import agent_runtime as module

    startup = AppConfig()
    changed = startup.model_copy(deep=True)
    changed.sandbox.max_cached_threads = 128
    changed.model.model = "other-model"
    agent = object()
    runtime = module.ReloadingAgentRuntime(
        config=startup, model=object(), tools=[], checkpointer=None, agent=agent
    )
    monkeypatch.setattr(module, "load_config", lambda: changed)
    assert runtime._select_agent() is agent
    assert runtime._config.sandbox.max_cached_threads == 256
    assert "重启后生效" in caplog.text


def test_cancel_waits_for_agent_preparation(monkeypatch):
    from mini_deerflow.runtime.agent_runtime import ReloadingAgentRuntime

    config = AppConfig()
    runtime = ReloadingAgentRuntime(
        config=config, model=object(), tools=[], checkpointer=None, agent=object()
    )
    started, finish, drained = threading.Event(), threading.Event(), threading.Event()

    def prepare():
        started.set()
        assert finish.wait(3)
        drained.set()
        return object()

    monkeypatch.setattr(runtime, "_select_agent", prepare)

    async def run():
        task = asyncio.create_task(runtime.ainvoke({}))
        assert await asyncio.to_thread(started.wait, 2)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert drained.is_set()

    asyncio.run(run())


def test_gateway_real_agent_uses_updated_budget_and_keeps_history(monkeypatch):
    from importlib import import_module
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from fastapi import FastAPI
    from langchain_core.language_models.fake_chat_models import (
        FakeMessagesListChatModel,
    )
    from langchain_core.messages import AIMessage, HumanMessage
    from mini_deerflow.runtime import agent_runtime

    gateway = import_module("app.gateway.app")

    class Model(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

    model = Model(responses=[AIMessage(content="first"), AIMessage(content="second")])
    with TemporaryDirectory(
        prefix=".cfg-", dir=Path(__file__).resolve().parents[3]
    ) as root:
        current = AppConfig(sandbox={"base_dir": root})
        seen = []

        def model_factory(**kwargs):
            seen.append((kwargs["provider"], kwargs["model"]))
            return model

        monkeypatch.setattr(
            gateway, "load_config", lambda: current.model_copy(deep=True)
        )
        monkeypatch.setattr(
            agent_runtime, "load_config", lambda: current.model_copy(deep=True)
        )
        monkeypatch.setattr(gateway, "create_chat_model", model_factory)

        async def run():
            app = FastAPI()
            async with gateway.lifespan(app):
                runtime = app.state.agent
                options = {
                    "config": {"configurable": {"thread_id": "t"}},
                    "context": {"user_id": "u", "thread_id": "t"},
                }
                await runtime.ainvoke(
                    {"messages": [HumanMessage(content="question-one")]}, **options
                )
                current.token_budget.max_tokens = 4321
                result = await runtime.ainvoke(
                    {"messages": [HumanMessage(content="question-two")]}, **options
                )
                assert runtime._config.token_budget.max_tokens == 4321
                assert {
                    m.content for m in result["messages"] if isinstance(m, HumanMessage)
                } == {"question-one", "question-two"}
                assert {tool.name for tool in runtime._tools} >= {
                    "add",
                    "multiply",
                    "division",
                    "read_file",
                }

        asyncio.run(run())
        assert seen == [("custom", "deepseek-v4.1-flash")]
