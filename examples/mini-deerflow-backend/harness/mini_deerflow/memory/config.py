"""宿主配置和生产私有配置分层；例：backend_config.retrieval_adapter=fts5。

旧平铺 max_fact_chars/max_input_chars 等近似策略已移除，不能叠加在生产更新器外。
生产参数由 DeerMemConfig 校验。未知顶层键明确报错；修改后重启共享后端。
"""

from pydantic import BaseModel, ConfigDict, Field
from .vendor.deermem.config import DeerMemConfig


class MemoryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False  # 关闭后仍清除旧 checkpoint 的记忆提示。
    injection_enabled: bool = True  # 仅关闭注入时仍可采集、管理和搜索。
    extraction_timeout_seconds: float = Field(default=60, gt=0, le=300)  # SDK 超时。
    shutdown_timeout_seconds: float = Field(default=120, gt=0, le=600)  # 队列排空预算。
    backend_config: DeerMemConfig = Field(
        default_factory=lambda: DeerMemConfig(
            token_counting="char",  # 生产支持的离线估算模式，避免首次联网取 BPE。
            debounce_seconds=5,
            max_wait_seconds=30,
            max_facts=30,
        )
    )

    def extraction_model_options(self, host_model):
        """默认复用宿主模型，显式 backend_config.model 时构造独立提取模型。

        复用教学工厂已有厂商能力，统一 SDK 超时，不能悄悄忽略专用模型配置。
        返回值可能包含操作员配置的凭据，禁止打印或保存到 checkpoint。
        """
        options = host_model.model_dump()
        requested = self.backend_config.model.model_dump(exclude_none=True)
        if requested.get("model"):
            options.update(requested)
        options["timeout"] = self.extraction_timeout_seconds
        return options
