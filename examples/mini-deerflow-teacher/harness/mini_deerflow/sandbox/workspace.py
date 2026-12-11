"""阶段 7 第一课：参照 ThreadDataMiddleware 管理每个 thread 的目录。

这是本地目录组织，不是容器、操作系统隔离或代码执行沙箱。
文件工具和 /mnt/user-data 虚拟路径解析由第二课的 files.py 接入。
"""

import asyncio
import hashlib
from pathlib import Path

from langchain.agents.middleware import AgentMiddleware


def identity_key(value):
    """身份是逻辑标识，不能直接当目录名；哈希避免 ../、盘符与非法字符。

    UTF-8 编码与 SHA-256 让相同身份跨 Run 稳定映射。用户和 thread 分层，
    即使两个用户使用相同 thread_id，也会进入不同目录。这不替代认证授权。
    """
    if not isinstance(value, str) or not value.strip():
        raise ValueError("user_id 和 thread_id 必须是非空字符串")
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class ThreadDataMiddleware(AgentMiddleware):
    """before_agent 初始化目录并把路径写入 State，每次执行重新按身份计算。"""

    def __init__(self, base_dir):
        """base_dir 是操作者配置的存储根目录，不接受模型工具参数指定。"""
        super().__init__()
        self.base_dir = Path(base_dir).resolve()

    def before_agent(self, state, runtime):
        context = runtime.context
        if not isinstance(context, dict):
            raise ValueError("工作目录初始化需要字典 context")
        root = (
            self.base_dir
            / "users"
            / identity_key(context.get("user_id"))
            / "threads"
            / identity_key(context.get("thread_id"))
            / "user-data"
        )
        paths = {}
        for name in ("workspace", "uploads", "outputs"):
            candidate = root / name
            # resolve 检测已有符号链接是否跳出配置根目录。不是对抗本机恶意
            # 进程的文件系统隔离；本阶段假设存储根由当前服务独占管理。
            if not candidate.resolve().is_relative_to(self.base_dir):
                raise PermissionError("工作目录不能超出配置根目录")
            candidate.mkdir(parents=True, exist_ok=True)
            paths[f"{name}_path"] = str(candidate.resolve())
        # 不相信 checkpoint 恢复的旧路径：每次根据当前执行身份重新计算。
        # 同 thread 不同 Run 复用目录，Run 结束不删除，便于后续处理文件。
        return {"thread_data": paths}

    async def abefore_agent(self, state, runtime):
        # mkdir/resolve 都是同步文件系统操作，移到工作线程避免阻塞事件循环。
        # 取消等待不会强杀已启动线程；幂等 mkdir 最终可能仍完成，目录可复用。
        # to_thread 接收“函数 + 参数”，不能写 self.before_agent(state, runtime)，
        # 后者会先在事件循环线程执行。await 等到线程返回字典再提交 State。
        # 本例 mkdir 幂等且不返回外部实例引用，因此不像 acquire 那样需要
        # shield 后排空并 release；取消时目录可能已创建，但无资源租约遗留。
        return await asyncio.to_thread(self.before_agent, state, runtime)
