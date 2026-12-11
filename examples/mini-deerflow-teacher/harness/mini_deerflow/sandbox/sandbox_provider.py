"""Provider 生命周期契约与进程级策略工厂，对应生产 sandbox_provider.py。"""

import importlib
import asyncio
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
        # async def 被调用时先产生协程对象；真正执行靠调用方 await 或调度。
        # to_thread 把同步 acquire 放到线程池：文件/SDK 等阻塞操作不占住
        # 事件循环，使其他 Run、HTTP 请求和 SSE 在等待期间仍可推进。
        # to_thread 自身返回协程；create_task 将它交给当前事件循环调度，
        # 并保留 task 引用，使外层取消后我们仍能追踪它是否完成。
        task = asyncio.create_task(
            asyncio.to_thread(self.acquire, thread_id, user_id=user_id)
        )
        try:
            # await 暂停当前协程等待结果，不是阻塞整个线程。
            # shield 隔离“外层协程被取消”对 task 的取消传播：外层仍会收到
            # CancelledError，但内部任务继续。它不是忽略用户取消。
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # 取消的是等待，不是强制停止工作线程。acquire 可能已创建资源，
            # 所以必须等它结束（排空），再决定是否需要释放获得的实例。
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    # 清理期间可能再次收到 cancel；继续等同一个 task，
                    # 不重新启动 acquire，也不让第二次取消跳过资源清理。
                    continue
                except Exception:
                    # 工作任务自身失败就结束等待；下面 exception() 取出异常，
                    # 不用该异常覆盖用户原本的取消信号。
                    break
            # cancelled() 判断任务是否被取消；exception() 读取完成任务的异常，
            # 无异常时才可用 result() 获取 ID。任务尚未完成时不能调用它们。
            if not task.cancelled() and task.exception() is None:
                self.release(task.result())
            # 将最初的 CancelledError 继续交给 RunManager，保持 cancelled 状态。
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
