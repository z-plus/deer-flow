"""认证与浏览器 CSRF 边界；示例：Cookie → 查用户 → request.state.user。

任何用户都能在 JSON 中写 user_id，因此它不能用作身份。此层只信任服务端
签名的 access_token，路由再做 owner 检查。新登录需同源；其他写请求还需
csrf_token Cookie 与 X-CSRF-Token 一致，不能添加任意 Authorization 绕过。
"""

import hmac
from urllib.parse import urlsplit

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

PUBLIC = {
    "/",
    "/api/auth/login",
    "/api/auth/register",
    "/api/auth/options",
    "/api/auth/default-login",
}
WRITES = {"POST", "PUT", "PATCH", "DELETE"}


def same_origin(request):
    origin = request.headers.get("origin")
    if origin is None:
        # curl 等非浏览器客户端可以没有 Origin，但受保护写请求仍检查 CSRF。
        return True
    try:
        parsed = urlsplit(origin)
        actual = urlsplit(str(request.url))
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.path
            or parsed.query
            or parsed.fragment
        ):
            return False

        def port(u):
            return u.port or (443 if u.scheme == "https" else 80)

        return (parsed.scheme, parsed.hostname.lower(), port(parsed)) == (
            actual.scheme,
            actual.hostname.lower(),
            port(actual),
        )
    except ValueError:
        return False


class IdentityMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        path = request.url.path
        if request.method in WRITES and not same_origin(request):
            return JSONResponse({"detail": "拒绝跨站请求"}, status_code=403)
        if path in PUBLIC:
            return await call_next(request)
        service = getattr(request.app.state, "auth", None)
        if service is None:
            return JSONResponse({"detail": "认证服务尚未就绪"}, status_code=503)
        token = request.cookies.get("access_token", "")
        user = await service.authenticate(token) if token else None
        if user is None:
            return JSONResponse({"detail": "请重新登录"}, status_code=401)
        request.state.user = user
        if request.method in WRITES:
            cookie = request.cookies.get("csrf_token", "")
            header = request.headers.get("X-CSRF-Token", "")
            # compare_digest 使用字节输入，恶意非 ASCII header 也不会导致 TypeError。
            if (
                not cookie
                or not header
                or not hmac.compare_digest(cookie.encode(), header.encode())
            ):
                return JSONResponse({"detail": "CSRF 校验失败"}, status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response


def current_user(request):
    """路由与后台身份的唯一 HTTP 来源，不回退到 body/query 的 user_id。"""
    from fastapi import HTTPException

    user = getattr(request.state, "user", None)
    if user is None:
        raise HTTPException(401, "请重新登录")
    return user


async def owned_run(request, run_id):
    """先检查 owner 再查询、取消或订阅；不同 owner 与不存在统一返回 404。"""
    from fastapi import HTTPException
    from mini_deerflow.runtime import RunNotFoundError

    try:
        return await request.app.state.run_manager.get_run(
            run_id, user_id=current_user(request).id
        )
    except RunNotFoundError:
        raise HTTPException(404, "执行不存在") from None
