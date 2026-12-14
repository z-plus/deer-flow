"""教学适配层：直接接入生产 DeerMem 存储、检索、更新，不再维护近似算法。

例：“以后用中文”经队列提交，模型提出 newFacts，生产门禁通过才写入事实 MD；
新对话 get_context 读取摘要并按查询/预算选事实，search 通过可重建的 FTS5 索引。
阅读本文件理解可信身份与生命周期，再进入 vendor/deer_mem.py 和 core/ 三个模块。
快照来源与哈希见 vendor/SOURCE.json；打包后的项目无需安装生产 Gateway。
"""

from copy import deepcopy
import json
from pathlib import Path
from threading import RLock

from langgraph.constants import TAG_NOSTREAM

from mini_deerflow.sandbox.workspace import identity_key
from .manager import MemoryManager
from .messages import MEMORY_MARKER
from .vendor.deer_mem import DeerMem


class LocalMemoryManager(MemoryManager):
    def __init__(self, root, config, model):
        """先保存依赖，start 才构建后端；专用模型避免内部提取流到用户界面。

        复用 workspace 的 identity_key(user_id) 用户目录，在其 memory 下保存。
        逻辑身份原样传生产作用域，不能提前哈希再交给路径层，避免重复哈希。
        """
        self.root = Path(root).expanduser().resolve()
        self.config = config.model_copy(deep=True)
        self.model = model.with_config(tags=[TAG_NOSTREAM])
        self._lock = RLock()
        self.backend = None
        self._closing = False
        self._closed = False

    def start(self):
        """创建单个生产后端及队列/仓库/更新器，强制所有仓库操作携带用户身份。

        host_llm 是依赖注入，不能写到 YAML/checkpoint。未指定存储根时沿用
        工作根；索引默认该根下 .retrieval，多实例须分别配置本地索引路径。
        """
        with self._lock:
            if self._closing:
                raise RuntimeError("已关闭的记忆服务不能重新启动")
            if self.backend is not None:
                return
            storage_root = Path(self.config.backend_config.storage_path or self.root)
            if (
                next(
                    storage_root.glob(
                        f"users/*/{self.config.backend_config.manifest_filename}"
                    ),
                    None,
                )
                is not None
            ):
                raise ValueError(
                    "检测到旧 DeerMem 用户目录，请停服后使用 scripts/migrate_memory_layout.py 显式迁移"
                )
            legacy = False
            for path in self.root.glob("users/*/memory/memory.json"):
                try:
                    document = json.loads(path.read_text(encoding="utf-8-sig"))
                except (OSError, UnicodeError, json.JSONDecodeError):
                    # 这里只识别旧教学格式。坏文件应由对应用户仓库报告损坏，
                    # 不应让其他所有用户的共享服务也无法启动，更不能覆盖坏文件。
                    continue
                if isinstance(document, dict) and document.get("version") == 1:
                    legacy = True
                    break
            if legacy:
                raise ValueError(
                    "检测到旧教学记忆格式，请停服后使用 scripts/migrate_teaching_memory.py 显式迁移"
                )
            settings = self.config.backend_config.model_dump(exclude_none=True)
            settings["storage_path"] = settings.get("storage_path") or str(self.root)
            settings["strict_user_scope"] = True
            settings["host_llm"] = self.model
            self.backend = DeerMem.from_config(settings)

    def _active(self):
        """在宿主锁内校验准入，关闭后不再向队列提交或访问关闭的索引。"""
        if self.backend is None or self._closing:
            raise RuntimeError("记忆服务尚未启动或正在关闭")
        return self.backend

    @property
    def injection_enabled(self):
        """与 enabled 区分：仅关闭注入时，后台仍可更新与检索。"""
        return self.config.injection_enabled

    @staticmethod
    def _identity(user_id):
        """只接受可信身份，保持逻辑 ID；磁盘目录统一由路径层执行 identity_key。"""
        identity_key(user_id)
        return user_id

    def add(self, thread_id, messages, *, user_id, immediate=False):
        """捕获原始消息快照；生产后端负责过滤工具意图、纯确认和信号检测。

        仅额外排除本项目的摘要/技能提醒。普通 add 防抖并合并信号；摘要前
        add_nowait 独立保护紧急片段、不推进普通水位。True 表示提交边界完成，
        不保证后台成功写盘，普通背压遵循生产告警跳过、下一轮重新提交的语义。
        """
        user = self._identity(user_id)
        identity_key(thread_id)
        snapshot = deepcopy(
            [
                m
                for m in messages
                if not m.additional_kwargs.get(MEMORY_MARKER)
                and m.name not in ("summary", "active_skills")
                and not m.additional_kwargs.get("deerflow_error_fallback")
            ]
        )
        with self._lock:
            backend = self._active()
            if immediate:
                backend.add_nowait(thread_id, snapshot, user_id=user)
            else:
                backend.add(thread_id, snapshot, user_id=user)
        return True

    def get_context(self, user_id, *, query=None):
        """生产格式化器负责转义和预算；此处只加标签，不双重 escape 事实。

        query 是当前用户问题，启用 relevance 时参与事实排序。冻结注入仍由
        中间件负责；injection_enabled 不影响后台捕获或管理级读取。
        """
        user = self._identity(user_id)
        with self._lock:
            backend = self._active()
            if not self.config.injection_enabled:
                return ""
            content = backend.get_context(user, query=query)
        return f"<memory>\n{content}\n</memory>" if content.strip() else ""

    def search(self, query, *, user_id, top_k=5, category=None, agent_name=None):
        """生产检索入口：FTS5/BM25 或相关性策略，类别过滤先于 top_k。

        索引是派生数据；失败时生产会从规范文件回退，不跨用户搜索。
        默认是词法检索而非向量检索，不把两者混称。
        """
        user = self._identity(user_id)
        with self._lock:
            return self._active().search(
                query, top_k, user_id=user, category=category, agent_name=agent_name
            )

    def get_memory(self, user_id, *, agent_name=None):
        """组装完整公开文档；事实从 Markdown 读取，manifest 不存事实列表。"""
        user = self._identity(user_id)
        with self._lock:
            return self._active().get_memory(user_id=user, agent_name=agent_name)

    def create_fact(
        self, user_id, content, *, category="context", confidence=0.5, agent_name=None
    ):
        """管理级定点创建，复用生产校验、容量控制及事实修订，不调用提取模型。"""
        user = self._identity(user_id)
        with self._lock:
            return self._active().create_fact(
                content, category, confidence, user_id=user, agent_name=agent_name
            )

    def update_fact(self, user_id, fact_id, **changes):
        """管理级定点更新，仓库只改目标事实并发出索引增量，不整库覆盖。"""
        user = self._identity(user_id)
        with self._lock:
            return self._active().update_fact(fact_id, user_id=user, **changes)

    def delete_fact(self, user_id, fact_id, *, agent_name=None):
        """删除绑定当前用户/agent；其他作用域的同名 ID 不能被借用。"""
        user = self._identity(user_id)
        with self._lock:
            return self._active().delete_fact(
                fact_id, user_id=user, agent_name=agent_name
            )

    def reload(self, user_id):
        """手工编辑 Markdown 后显式重载，依然以磁盘规范事实为权威来源。"""
        user = self._identity(user_id)
        with self._lock:
            return self._active().reload_memory(user_id=user)

    def rebuild_index(self):
        """从生产仓库接口重建派生索引，便于故障恢复和离线验收。"""
        with self._lock:
            return self._active().warm_retrieval()

    def close(self):
        """先关闭准入、按生产预算排空，成功后才关闭派生 SQLite 连接。

        同步模型无法被强杀。排空超时明确抛错，不关闭仍可能使用中的索引；
        可待后台工作结束后重试 close。异步调用由 aclose 在线程池中排空。
        """
        with self._lock:
            if self._closed:
                return
            self._closing = True
            backend = self.backend
        if backend is not None:
            if not backend.shutdown_flush(self.config.shutdown_timeout_seconds):
                raise TimeoutError("长期记忆队列未能在关闭预算内排空")
            backend.close()
        with self._lock:
            self._closed = True
