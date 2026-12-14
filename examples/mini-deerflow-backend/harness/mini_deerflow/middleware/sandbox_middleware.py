"""立即获取 Sandbox 的 Agent 中间件与按执行身份取实例的唯一入口。"""

from langchain.agents.middleware import AgentMiddleware

from mini_deerflow.sandbox.sandbox_provider import get_sandbox_provider

_LEASE = "_sandbox_lease_id"


def release_runtime_sandbox(context):
    """幂等释放本次执行引用；after_agent 与 RunManager.finally 共用。

    只保存 ID，不将 Provider 客户端对象放进 State/checkpoint。先 pop
    防止正常完成和 finally 重复释放同一引用。配置在服务运行时不可替换。
    """
    if isinstance(context, dict):
        sandbox_id = context.pop(_LEASE, None)
        if sandbox_id is not None:
            try:
                get_sandbox_provider().release(sandbox_id)
            except Exception:
                # 保留失败引用以便外围 finally 重试，不把失败伪装为已释放。
                context[_LEASE] = sandbox_id
                raise


def sandbox_from_runtime(runtime):
    """工具只按当前身份取实例；拒绝把其他 thread 的旧 sandbox_id 当授权。"""
    context = runtime.context
    if not isinstance(context, dict) or not context.get(_LEASE):
        # 沙箱不存在，则报错
        raise RuntimeError("当前执行未获取 Sandbox，请接入 SandboxMiddleware")
    sandbox = get_sandbox_provider().get_scoped(
        context[_LEASE],
        thread_id=context.get("thread_id"),
        user_id=context.get("user_id"),
    )
    if sandbox is None:
        raise PermissionError("Sandbox 不存在或不属于当前用户/thread")
    return sandbox


class SandboxMiddleware(AgentMiddleware):
    """本课使用 eager 模式；恢复旧 checkpoint 时也重新 acquire 当前身份。"""

    def _prepare(self, runtime):
        if not isinstance(runtime.context, dict):
            raise ValueError("Sandbox 初始化需要字典 context")
        # identity_key 的格式验证最终也在具体 Provider 进行。这里要求接口
        # 的两个身份都存在，不从 checkpoint 或模型参数补造身份。
        # me: 如果上下文中缺少 userid 或者 thread_id 则这个沙箱无法使用
        for key in ("user_id", "thread_id"):
            value = runtime.context.get(key)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"缺少有效的 {key}")
        # 防止二次触发before_agent时，导致同一个sandbox_id 被引用多次
        release_runtime_sandbox(runtime.context)
        return get_sandbox_provider()

    @staticmethod
    def _update(runtime, sandbox_id):
        runtime.context[_LEASE] = sandbox_id
        # 整个字段覆盖，恢复的旧 ID 不影响当前 Provider 的归属选择。
        return {"sandbox": {"sandbox_id": sandbox_id}}

    def before_agent(self, state, runtime):
        provider = self._prepare(runtime)
        return self._update(
            runtime,
            provider.acquire(
                runtime.context["thread_id"], user_id=runtime.context["user_id"]
            ),
        )

    async def abefore_agent(self, state, runtime):
        provider = self._prepare(runtime)
        # 获取可能涉及磁盘或将来的网络，等待时让出事件循环。只有 await
        # 成功拿到 ID 才写 State；若取消，acquire_async 负责回收创建结果。
        sandbox_id = await provider.acquire_async(
            runtime.context["thread_id"], user_id=runtime.context["user_id"]
        )
        return self._update(runtime, sandbox_id)

    def after_agent(self, state, runtime):
        release_runtime_sandbox(runtime.context)

    async def aafter_agent(self, state, runtime):
        # 本课 release 为短小内存引用操作；真实远程删除应另实现可取消排空的
        # release_async。后续接入远程前必须补齐，而不能在事件循环做网络删除。
        release_runtime_sandbox(runtime.context)
