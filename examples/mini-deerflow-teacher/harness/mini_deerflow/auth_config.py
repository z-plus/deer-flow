"""可信身份策略；密钥本身不进入可提交的 YAML。

例：有效期为 7 天，开放本地注册。注册只创建普通账号，没有“首个用户自动
接管历史数据”的行为。JWT 密钥保存在工作根目录 auth/jwt_secret，重启可复用。
"""

from pydantic import BaseModel, ConfigDict, Field


class AuthConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    allow_registration: bool = True  # 允许创建普通账号，不授予管理权限或旧数据所有权。
    # 用户要求的本地便利模式：开启后可无密码领取 local-user 的登录 Cookie，
    # 访问其原有数据；不是管理员权限。默认关闭，切换后重启以更新启动快照。
    allow_default_login: bool = False
    token_expiry_days: int = Field(
        default=7, ge=1, le=30
    )  # JWT 最长有效期；Cookie 另按请求安全性决定是否持久。
    login_attempts: int = Field(
        default=10, ge=1, le=100
    )  # 单对端窗口内注册/登录/改密合计次数，含成功请求。
    login_window_seconds: int = Field(
        default=60, ge=1
    )  # 进程内计数窗口，不冒充共享数据库限流。
