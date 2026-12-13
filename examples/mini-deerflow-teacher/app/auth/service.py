"""本地身份服务，参照 DeerFlow auth/password.py、jwt.py 和 LocalAuthProvider。

完整例：注册 → SHA256/base64 预哈希后 bcrypt 保存 → 登录核验 → 签发
含 sub/exp/iat/ver 的 JWT → 每次请求验签并查用户 → 注入可信身份。
JWT 不加密，不能放密码；sub 是服务器生成 UUID，ver 对应数据库 token_version。
"""

import asyncio
import base64
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
import hashlib
import os
from pathlib import Path
import secrets
import time

import bcrypt
import jwt
from mini_deerflow.persistence.users import User

DEFAULT_USER_ID = "local-user"


def load_secret(path):
    """只在启动时在线程池调用；密钥不输出，不由 HTTP API 配置。

    O_EXCL 防止覆盖已有密钥；POSIX 请求 0600 权限，Windows 继承目录 ACL。
    发现损坏/半写入文件时停止启动，不随机换密钥导致所有旧会话静默失效。
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        value = path.read_text(encoding="utf-8").strip()
    else:
        value = secrets.token_urlsafe(48)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(value)
    if len(value) < 32:
        raise ValueError("JWT 密钥文件无效，请由操作员检查")
    return value


def _pre_hash(password):
    # 与 DeerFlow v2 一致：完整 UTF-8 密码参与 SHA256，避免 bcrypt 72 字节截断。
    return base64.b64encode(hashlib.sha256(password.encode("utf-8")).digest())


def hash_password(password):
    return "$dfv2$" + bcrypt.hashpw(_pre_hash(password), bcrypt.gensalt()).decode(
        "ascii"
    )


def verify_password(password, hashed):
    try:
        return hashed.startswith("$dfv2$") and bcrypt.checkpw(
            _pre_hash(password), hashed[6:].encode("ascii")
        )
    except (ValueError, UnicodeError):
        return False


class AuthService:
    def __init__(self, users, config, secret):
        self.users, self.config, self._secret = (
            users,
            config.model_copy(deep=True),
            secret,
        )
        self._attempts = OrderedDict()
        self._dummy_hash = None

    async def prepare(self):
        # bcrypt 是 CPU 阻塞操作，放在线程池；不存在邮箱也做同等级验证，
        # 避免“用户不存在立即返回”形成明显时序差异。只保存虚拟密码的哈希。
        self._dummy_hash = await asyncio.to_thread(
            hash_password, secrets.token_urlsafe(32)
        )

    def throttle(self, address):
        """进程内认证频率控制，单循环内无 await；不冒充多 worker 分布式限流。"""
        now = time.monotonic()
        count, start = self._attempts.pop(address, (0, now))
        if now - start >= self.config.login_window_seconds:
            count, start = 0, now
        self._attempts[address] = (count + 1, start)
        if len(self._attempts) > 4096:
            self._attempts.popitem(last=False)
        return count < self.config.login_attempts

    async def login(self, email, password):
        user = await self.users.by_email(email)
        valid = await asyncio.to_thread(
            verify_password, password, user.password_hash if user else self._dummy_hash
        )
        return user if valid and user and not user.disabled else None

    def token(self, user):
        now = datetime.now(UTC)
        return jwt.encode(
            {
                "sub": user.id,
                "iat": now,
                "exp": now + timedelta(days=self.config.token_expiry_days),
                "ver": user.token_version,
                # 默认账号不伪造数据库用户，显式标记会话来源便于关闭开关后拒绝。
                "mode": "default" if user.id == DEFAULT_USER_ID else "password",
            },
            self._secret,
            algorithm="HS256",
        )

    async def authenticate(self, token):
        try:
            # 固定算法并要求必要字段；不从客户端 token 的 alg 决定可接受算法。
            payload = jwt.decode(
                token,
                self._secret,
                algorithms=["HS256"],
                options={"require": ["sub", "exp", "iat", "ver"]},
            )
            if not isinstance(payload["sub"], str) or type(payload["ver"]) is not int:
                return None
        except jwt.PyJWTError:
            return None
        if payload["sub"] == DEFAULT_USER_ID:
            if (
                self.config.allow_default_login
                and payload.get("mode") == "default"
                and payload["ver"] == 0
            ):
                return self.default_user()
            return None
        user = await self.users.get(payload["sub"])
        # 验签通过不等于账户仍可用；禁用、删除、改密版本变化都必须拒绝。
        return (
            user
            if user and not user.disabled and user.token_version == payload["ver"]
            else None
        )

    def default_user(self):
        """固定身份由操作员开关决定；不接受邮箱、JSON 或 query 选择其他身份。

        不创建 mini_users 行、不迁移旧表。Thread/Run/checkpoint/workspace 已经
        使用 local-user 归属，因此拿到同一身份即可继续访问，原数据无需移动。
        """
        if not self.config.allow_default_login:
            raise PermissionError("默认账号登录未开启")
        return User(DEFAULT_USER_ID, DEFAULT_USER_ID, "")
