"""本地账户 HTTP 入口；返回公开身份，绝不返回哈希或 JWT 给 JavaScript。

注册/登录 → 服务端写 HttpOnly Cookie → GET /me 恢复会话 → 后续写请求
携带 csrf_token。改密递增 token_version；退出清理当前浏览器 Cookie，与生产一致。
"""

import asyncio
from ipaddress import ip_address
import secrets

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.auth.middleware import current_user
from app.auth.service import DEFAULT_USER_ID, hash_password, verify_password

router = APIRouter(prefix="/api/auth", tags=["auth"])


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(
        min_length=3, max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$"
    )
    password: str = Field(min_length=6, max_length=1024, repr=False)


class ChangePassword(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current_password: str = Field(min_length=1, max_length=1024, repr=False)
    new_password: str = Field(min_length=6, max_length=1024, repr=False)


class DefaultLogin(BaseModel):
    model_config = ConfigDict(extra="forbid")


@router.get("/options")
async def options(request: Request, response: Response):
    """查询登录页功能开关：是否允许注册、是否允许默认 local-user 登录。

    无需登录；只返回公开配置，并禁止浏览器缓存响应。
    """
    response.headers["Cache-Control"] = "no-store"
    config = request.app.state.auth.config
    return {
        "allow_registration": config.allow_registration,
        "allow_default_login": config.allow_default_login,
    }


@router.post("/default-login")
async def default_login(body: DefaultLogin, request: Request, response: Response):
    """使用配置允许的默认 local-user 身份登录，签发认证和 CSRF Cookie。

    不创建普通账号；开关关闭时返回 403，后续请求仍执行资源归属校验。
    """
    # 与首次密码登录一样检查 Origin、限流，再签发正常 Cookie/CSRF 对；
    # 之后仍要过身份和 owner 检查，并非对所有 HTTP 请求直接关闭认证。
    limited(request)
    try:
        user = request.app.state.auth.default_user()
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from None
    return issue(request, response, user)


def issue(request, response, user):
    """Cookie 策略参照生产：HTTPS 或 loopback 可持久，普通 HTTP 只会话级。

    Secure 只取当前请求 scheme，不自行信任客户端伪造的 X-Forwarded-*。
    访问令牌 HttpOnly；CSRF Cookie 要能被前端读取并回填到自定义请求头。
    """
    secure = request.url.scheme == "https"
    host = request.url.hostname or ""
    try:
        local = ip_address(host).is_loopback
    except ValueError:
        local = host == "localhost" or host.endswith(".localhost")
    age = (
        request.app.state.auth.config.token_expiry_days * 86400
        if secure or local
        else None
    )
    response.set_cookie(
        "access_token",
        request.app.state.auth.token(user),
        httponly=True,
        secure=secure,
        samesite="lax",
        max_age=age,
    )
    response.set_cookie(
        "csrf_token",
        secrets.token_urlsafe(48),
        httponly=False,
        secure=secure,
        samesite="strict",
        max_age=age,
    )
    response.headers["Cache-Control"] = "no-store"
    return user.public()


def limited(request):
    # 使用直接对端地址，不从可伪造的 Forwarded 头获取限流身份。
    address = request.client.host if request.client else "unknown"
    if not request.app.state.auth.throttle(address):
        raise HTTPException(429, "认证请求过于频繁，请稍后重试")


@router.post("/register", status_code=201)
async def register(body: Credentials, request: Request, response: Response):
    """用邮箱和密码注册数据库账号，成功后自动登录并返回公开用户信息。

    服务端校验参数、限制请求频率并保存密码哈希；注册关闭返回 403，
    账号冲突返回 409，成功返回 201，同时设置认证和 CSRF Cookie。
    """
    limited(request)
    service = request.app.state.auth
    if not service.config.allow_registration:
        raise HTTPException(403, "操作员已关闭注册")
    hashed = await asyncio.to_thread(hash_password, body.password)
    try:
        user = await service.users.create(body.email.strip().lower(), hashed)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    return issue(request, response, user)


@router.post("/login")
async def login(body: Credentials, request: Request, response: Response):
    """验证邮箱和密码，成功后设置会话 Cookie；凭据错误统一返回 401。"""
    limited(request)
    user = await request.app.state.auth.login(body.email.strip().lower(), body.password)
    if user is None:
        raise HTTPException(401, "邮箱或密码错误")
    return issue(request, response, user)


@router.get("/me")
async def me(request: Request, response: Response):
    """查询已认证的当前用户，供前端刷新页面后恢复登录状态。

    身份来自认证中间件，不接受客户端指定 user_id，不返回密码哈希。
    """
    response.headers["Cache-Control"] = "no-store"
    return current_user(request).public()


@router.post("/logout")
async def logout(request: Request, response: Response):
    """退出当前浏览器会话，删除认证和 CSRF Cookie。

    不删除账号、对话或 Run，也不撤销已经复制到其他位置的 JWT。
    """
    # 和生产一致，仅清除当前 Cookie；复制出去的 JWT 不因退出自动撤销。
    # 全部旧会话失效通过改密后的 token_version 校验实现。
    for name in ("access_token", "csrf_token"):
        response.delete_cookie(
            name,
            secure=request.url.scheme == "https",
            samesite="lax" if name == "access_token" else "strict",
        )
    response.headers["Cache-Control"] = "no-store"
    return {"message": "已退出"}


@router.post("/change-password")
async def change_password(body: ChangePassword, request: Request, response: Response):
    """验证旧密码并更新当前账号密码，递增令牌版本后签发新会话。

    旧版本令牌后续校验失效；默认 local-user 没有密码，不支持此操作。
    """
    limited(request)
    user = current_user(request)
    if user.id == DEFAULT_USER_ID:
        raise HTTPException(403, "默认账号没有密码，请使用普通账号修改密码")
    if not await asyncio.to_thread(
        verify_password, body.current_password, user.password_hash
    ):
        raise HTTPException(401, "当前密码错误")
    hashed = await asyncio.to_thread(hash_password, body.new_password)
    user = await request.app.state.auth.users.change_password(user.id, hashed)
    return issue(request, response, user)
