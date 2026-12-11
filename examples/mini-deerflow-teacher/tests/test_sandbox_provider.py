"""策略工厂、身份校验、复用释放和非本地适配器替身验证。"""

import asyncio
import json
from types import SimpleNamespace

import pytest

from mini_deerflow.sandbox import (
    Sandbox,
    SandboxConfig,
    SandboxProvider,
    create_sandbox_provider,
    get_sandbox_provider,
    shutdown_sandbox_provider,
)
from mini_deerflow.sandbox.middleware import (
    SandboxMiddleware,
    release_runtime_sandbox,
    sandbox_from_runtime,
)
from mini_deerflow.tools.filesystem import write_file, read_file, glob, bash


@pytest.fixture(autouse=True)
def cleanup_provider():
    yield
    shutdown_sandbox_provider()


def test_local_identity_cache_and_reacquire(tmp_path):
    provider = create_sandbox_provider(
        SandboxConfig(base_dir=tmp_path, max_cached_threads=1)
    )
    first = provider.acquire("t", user_id="u")
    again = provider.acquire("t", user_id="u")
    assert first == again
    sandbox = provider.get(first)
    sandbox.write_file("/mnt/user-data/workspace/a.txt", "persisted")
    assert provider.get_scoped(first, thread_id="t", user_id="other") is None
    second = provider.acquire("other", user_id="u")
    assert provider.get(first) is sandbox  # 两个引用都活跃，不能为缓存上限强制回收。
    provider.release(first)
    provider.release(first)
    assert provider.get(first) is None
    provider.release(second)
    restored = provider.acquire("t", user_id="u")
    assert (
        provider.get(restored).read_file("/mnt/user-data/workspace/a.txt")
        == "persisted"
    )
    provider.release(restored)
    provider.shutdown()


def test_unknown_and_remote_fail_closed(tmp_path):
    with pytest.raises(ValueError):
        create_sandbox_provider(SandboxConfig(use="typo", base_dir=tmp_path))
    with pytest.raises(NotImplementedError):
        create_sandbox_provider(SandboxConfig(use="remote", base_dir=tmp_path))
    with pytest.raises(TypeError):
        create_sandbox_provider(SandboxConfig(use="builtins:dict", base_dir=tmp_path))


def test_checkpoint_id_is_not_authority_and_release_is_idempotent(tmp_path):
    provider = get_sandbox_provider(SandboxConfig(base_dir=tmp_path))
    foreign = provider.acquire("other", user_id="someone")
    runtime = SimpleNamespace(
        context={"thread_id": "t", "user_id": "u"},
        state={"sandbox": {"sandbox_id": foreign}},
    )
    update = SandboxMiddleware().before_agent(runtime.state, runtime)
    runtime.state.update(update)
    assert sandbox_from_runtime(runtime).id != foreign
    runtime.context["user_id"] = "forged"
    with pytest.raises(PermissionError):
        sandbox_from_runtime(runtime)
    release_runtime_sandbox(runtime.context)
    release_runtime_sandbox(runtime.context)
    provider.release(foreign)


class MemorySandbox(Sandbox):
    """仅测试统一协议，不实现任何网络或宿主文件操作，不是远程产品。"""

    def __init__(self, id):
        super().__init__(id)
        self.files = {}

    def read_file(self, path, start_line=None, end_line=None):
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]

    def write_file(self, path, content, append=False):
        self.files[path] = (self.files.get(path, "") if append else "") + content

    def list_dir(self, path, max_depth=1):
        return list(self.files)

    def glob(self, path, pattern, *, include_dirs=False, max_results=200):
        return list(self.files)[:max_results], len(self.files) > max_results

    def execute_command(self, command, timeout=None):
        return json.dumps(
            {
                "stdout": "adapter-output",
                "stderr": "",
                "exit_code": 0,
                "stop_reason": None,
            }
        )

    async def execute_command_async(self, command, timeout=None):
        return self.execute_command(command, timeout)


class MemoryProvider(SandboxProvider):
    def __init__(self, config):
        super().__init__(config)
        self.sandbox = MemorySandbox("memory-test")
        self.owner = None
        self.refs = 0

    def acquire(self, thread_id, *, user_id):
        self.owner = (user_id, thread_id)
        self.refs += 1
        return self.sandbox.id

    def get(self, sandbox_id):
        return self.sandbox if sandbox_id == self.sandbox.id else None

    def get_scoped(self, sandbox_id, *, thread_id, user_id):
        return self.get(sandbox_id) if self.owner == (user_id, thread_id) else None

    def release(self, sandbox_id):
        self.refs -= 1

    def shutdown(self):
        assert self.refs == 0


def test_custom_provider_tools_need_no_local_thread_data(tmp_path):
    get_sandbox_provider(
        SandboxConfig(use=f"{__name__}:MemoryProvider", base_dir=tmp_path)
    )
    runtime = SimpleNamespace(context={"user_id": "u", "thread_id": "t"}, state={})
    runtime.state.update(SandboxMiddleware().before_agent({}, runtime))
    try:
        path = "/mnt/user-data/workspace/test.txt"
        assert write_file(runtime, path, "adapter") == "OK"
        assert read_file(runtime, path) == "adapter"
        assert json.loads(glob(runtime, "*"))["paths"] == [path]
        assert json.loads(bash(runtime, "fake-command"))["stdout"] == "adapter-output"
    finally:
        release_runtime_sandbox(runtime.context)


def test_failed_graph_runmanager_finally_releases_sandbox(tmp_path):
    from mini_deerflow.runtime import RunManager
    from mini_deerflow.streaming import MemoryStreamBridge

    class Agent:
        async def astream(self, input, *, context, config, stream_mode):
            runtime = SimpleNamespace(context=context)
            await SandboxMiddleware().abefore_agent({}, runtime)
            raise RuntimeError("model aborted before after_agent")
            yield  # 保持异步生成器接口。

    provider = get_sandbox_provider(SandboxConfig(base_dir=tmp_path))

    async def run():
        manager = RunManager(Agent(), MemoryStreamBridge())
        snapshot = await manager.create_run(thread_id="t", user_id="u", message="hi")
        task = manager._tasks[snapshot.run_id]
        await task
        assert (await manager.get_run(snapshot.run_id)).status == "failed"
        await manager.aclose()

    asyncio.run(run())
    # shutdown 拒绝任何残留活动引用；没有此 finally 兜底时这里会失败。
    provider.shutdown()


def test_cancel_during_acquire_drains_and_releases(tmp_path):
    import threading

    class SlowProvider(MemoryProvider):
        def __init__(self, config):
            super().__init__(config)
            self.started = threading.Event()
            self.finish = threading.Event()

        def acquire(self, thread_id, *, user_id):
            self.started.set()
            assert self.finish.wait(timeout=3)
            return super().acquire(thread_id, user_id=user_id)

    provider = SlowProvider(SandboxConfig(base_dir=tmp_path))

    async def run():
        task = asyncio.create_task(provider.acquire_async("t", user_id="u"))
        assert await asyncio.to_thread(provider.started.wait, 2)
        task.cancel()
        provider.finish.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=3)

    asyncio.run(run())
    assert provider.refs == 0


def test_gateway_startup_error_shuts_provider(tmp_path, monkeypatch):
    from importlib import import_module
    from fastapi import FastAPI

    gateway = import_module("app.gateway.app")
    from mini_deerflow.config import AppConfig

    monkeypatch.setattr(
        gateway, "load_config", lambda: AppConfig(sandbox={"base_dir": str(tmp_path)})
    )
    created = []
    original = gateway.get_sandbox_provider

    def capture(config):
        provider = original(config)
        created.append(provider)
        return provider

    def fail_model(**kwargs):
        raise ValueError("bad model configuration")

    monkeypatch.setattr(gateway, "get_sandbox_provider", capture)
    monkeypatch.setattr(gateway, "create_chat_model", fail_model)

    async def run():
        with pytest.raises(ValueError, match="bad model"):
            async with gateway.lifespan(FastAPI()):
                pass

    asyncio.run(run())
    assert created[0]._closed is True
