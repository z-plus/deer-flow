"""按用户/thread 管理 LocalSandbox：稳定身份、缓存复用和执行引用。"""

import threading
from collections import OrderedDict
from types import SimpleNamespace

from ..sandbox_provider import SandboxProvider
from ..workspace import ThreadDataMiddleware, identity_key
from .local_sandbox import LocalSandbox


class LocalSandboxProvider(SandboxProvider):
    def __init__(self, config):
        super().__init__(config)
        self._instances = OrderedDict()
        self._owners = {}
        self._refs = {}
        self._lock = threading.RLock()
        self._closed = False

    def acquire(self, thread_id, *, user_id):
        # ID 使用两个完整摘要且明确分隔，不因用户自带冒号而产生碰撞。
        sandbox_id = f"local:{identity_key(user_id)}:{identity_key(thread_id)}"
        with self._lock:
            if self._closed:
                raise RuntimeError("SandboxProvider 已关闭")
            if sandbox_id not in self._instances:
                # 本地 mkdir 很短；统一加锁保证同一身份不会重复构造。
                # 未来远程创建需独立获取串行器，不能照搬在大锁内做网络 I/O。
                context = {"user_id": user_id, "thread_id": thread_id}
                paths = ThreadDataMiddleware(self.config.base_dir).before_agent(
                    {}, SimpleNamespace(context=context)
                )["thread_data"]
                self._instances[sandbox_id] = LocalSandbox(
                    sandbox_id, paths, allow_host_bash=self.config.allow_host_bash
                )
                self._owners[sandbox_id] = (user_id, thread_id)
                self._refs[sandbox_id] = 0
            self._refs[sandbox_id] += 1
            self._instances.move_to_end(sandbox_id)
            self._evict()
            return sandbox_id

    def _evict(self):
        # 只清理闲置实例，不删除磁盘数据；活动引用多时允许暂时超过缓存上限。
        for sandbox_id in list(self._instances):
            if len(self._instances) <= self.config.max_cached_threads:
                break
            if self._refs[sandbox_id] == 0:
                self._instances.pop(sandbox_id)
                self._owners.pop(sandbox_id)
                self._refs.pop(sandbox_id)

    def get(self, sandbox_id):
        with self._lock:
            return self._instances.get(sandbox_id)

    def get_scoped(self, sandbox_id, *, thread_id, user_id):
        with self._lock:
            if self._owners.get(sandbox_id) != (user_id, thread_id):
                return None
            return self._instances.get(sandbox_id)

    def release(self, sandbox_id):
        with self._lock:
            if sandbox_id in self._refs:
                self._refs[sandbox_id] = max(0, self._refs[sandbox_id] - 1)
                self._evict()

    def shutdown(self):
        with self._lock:
            if any(self._refs.values()):
                raise RuntimeError("仍有活动 Sandbox 引用，先关闭并排空 RunManager")
            self._closed = True
            self._instances.clear()
            self._owners.clear()
            self._refs.clear()
