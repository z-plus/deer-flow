"""Provider 生命周期契约与进程级策略工厂，对应生产 sandbox_provider.py。"""

import asyncio
import importlib
import threading
from abc import ABC, abstractmethod

from .config import SandboxConfig


class SandboxProvider(ABC):
    """管理环境，不执行模型工具业务；同一用户/thread 可复用环境。"""

    def __init__(self, config: SandboxConfig):
        self.config = config

    @abstractmethod
    def acquire(self, thread_id: str, *, user_id: str) -> str:
        """获取环境并返回 ID；本课每次 acquire 持有一次引用。"""

    async def acquire_async(self, thread_id: str, *, user_id: str) -> str:
        """同步生命周期移到线程；取消时排空创建并释放获得的引用。

        与生产的异步生命周期方向一致：远程创建一旦开始，取消等待不等于
        资源不存在，必须取得创建结果后回收，不能丢弃后台创建任务。
        """
        task = asyncio.create_task(
            asyncio.to_thread(self.acquire, thread_id, user_id=user_id)
        )
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not task.cancelled() and task.exception() is None:
                self.release(task.result())
            raise

    @abstractmethod
    def get(self, sandbox_id: str):
        """仅查内存已有实例，不在查找中隐式创建远程资源。"""

    @abstractmethod
    def get_scoped(self, sandbox_id: str, *, thread_id: str, user_id: str):
        """验证实例归属后返回；不能只信任 checkpoint 中可陈旧的 ID。"""

    @abstractmethod
    def release(self, sandbox_id: str) -> None:
        """释放执行引用；不等于删除用户文件。"""

    @abstractmethod
    def shutdown(self) -> None:
        """Gateway 关闭后释放缓存或客户端资源。"""


_provider = None
_lock = threading.Lock()


def create_sandbox_provider(config: SandboxConfig) -> SandboxProvider:
    """按可信配置选择类，只在启动时构造；失败直接暴露，不回退成本机。"""
    if config.use == "local":
        from .local.local_sandbox_provider import LocalSandboxProvider

        cls = LocalSandboxProvider
    elif config.use == "remote":
        raise NotImplementedError(
            "远程 Sandbox 尚未接入，请配置已实现的 Provider 类路径"
        )
    elif ":" in config.use:
        module, name = config.use.rsplit(":", 1)
        cls = getattr(importlib.import_module(module), name)
        if not isinstance(cls, type) or not issubclass(cls, SandboxProvider):
            raise TypeError("配置的类必须继承 SandboxProvider")
    else:
        raise ValueError(f"未知 Sandbox 策略：{config.use}")
    return cls(config)


def get_sandbox_provider(config: SandboxConfig | None = None) -> SandboxProvider:
    """进程共享 Provider；显式新配置不能静默替换仍在执行的实例。"""
    global _provider
    with _lock:
        existing = _provider
    if existing is not None:
        if config is not None and existing.config != config:
            raise RuntimeError("已有不同配置的 SandboxProvider，请先关闭服务后重新配置")
        return existing
    requested = config or SandboxConfig.from_config()
    # 动态导入和构造可能涉及外部代码，不能在持有工厂锁时执行。
    candidate = create_sandbox_provider(requested)
    with _lock:
        if _provider is None:
            _provider = candidate
            return candidate
        winner = _provider
    candidate.shutdown()
    if winner.config != requested:
        raise RuntimeError("并发初始化了不同 Sandbox 配置")
    return winner


def shutdown_sandbox_provider():
    """仅在停止接收新 Run、排空运行后调用；失败时保留引用方便重试。"""
    global _provider
    with _lock:
        provider = _provider
    if provider is not None:
        provider.shutdown()
        with _lock:
            if _provider is provider:
                _provider = None
