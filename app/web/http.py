import re
from collections.abc import Awaitable, Callable
from contextlib import suppress

from aiohttp import web

from app.web.auth import SESSION_SECONDS, WebAuth

NO_STORE = {"Cache-Control": "no-store"}
LOCAL_HOST = re.compile(r"(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]+)?|::1")


def api_error(status: int, code: str, message: str, *, retry_after: int | None = None) -> web.Response:
    error = {"code": code, "message": message}
    headers = NO_STORE.copy()
    if retry_after is not None:
        error["retry_after"] = retry_after
        headers["Retry-After"] = str(retry_after)
    return web.json_response({"error": error}, status=status, headers=headers)


def add_auth_routes(
    app: web.Application, auth: WebAuth, user: dict, close_peers: Callable[[str], Awaitable[None]],
    cookie_name: str, cookie_flags: dict,
) -> None:
    def password_required() -> web.Response:
        return api_error(401, "password_required", "还没有设置网页密码，只能在本机打开")

    def success(*, issue: bool) -> web.Response:
        response = web.json_response({"user": user, "password": auth.has_password}, headers=NO_STORE)
        if issue:
            response.set_cookie(cookie_name, auth.issue(), max_age=SESSION_SECONDS, **cookie_flags)
        return response

    async def me(request: web.Request) -> web.Response:
        if not auth.has_password and not LOCAL_HOST.fullmatch(request.host.lower()):
            return password_required()
        session = auth.verify(request.cookies.get(cookie_name, ""))
        if session is None and auth.has_password:
            return api_error(401, "unauthorized", "未登录")
        return success(issue=session is None)

    async def login(request: web.Request) -> web.Response:
        if not auth.has_password:
            return password_required()
        body = None
        if request.content_type == "application/json":
            with suppress(ValueError, RecursionError):
                body = await request.json()
        password = body.get("password") if isinstance(body, dict) else None
        if not isinstance(password, str):
            return api_error(400, "invalid_login", "需要 JSON 密码字段")
        verified = await auth.check_password(password)
        if verified is None:
            return api_error(429, "rate_limited", "尝试次数太多，稍后再试")
        if not verified:
            return api_error(401, "bad_password", "密码不对")
        return success(issue=True)

    async def logout(request: web.Request) -> web.Response:
        session = auth.verify(request.cookies.get(cookie_name, ""))
        if session is not None:
            auth.revoke(session)
            await close_peers(session)
        response = web.Response(status=204, headers=NO_STORE)
        response.set_cookie(cookie_name, "", max_age=0, **cookie_flags)
        return response

    app.router.add_get("/api/me", me)
    app.router.add_post("/api/login", login)
    app.router.add_post("/api/logout", logout)
