"""应用记录和 checkpoint 的统一存储生命周期。"""

from .config import DatabaseConfig
from .provider import open_storage

__all__ = ["DatabaseConfig", "open_storage"]
