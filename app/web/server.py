import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from aiohttp import BodyPartReader, web
from aiohttp.http_exceptions import BadHttpMessage

from app.config import Settings, load_file_environment
from app.inner.conversation import Conversation
from app.inner.recall import RecallChanged, recall, valid_recall
from app.llm.deepseek import LLMError
from app.web.auth import COOKIE_NAME, WebAuth
from app.web.chat import CARD_SWITCH_UNAVAILABLE, WebChat
from app.web.http import NO_STORE, add_auth_routes, api_error

logger = logging.getLogger(__name__)
STATIC_ROOT = Path(__file__).resolve().parents[2] / "web"
STATIC_FILES = (
    "index.html", "app.js", "home.js", "styles.css", "sw.js", "manifest.webmanifest", "icon.svg",
    "drafts.js", "words.js", "letter.js", "mail.js",
    "recall.js", "dialog.js",
)
MAX_CARD_BYTES = 10 * 1024 * 1024


@web.middleware
async def api_requests(request: web.Request, handler):
    if not request.path.startswith("/api/"):
        return await handler(request)
    origin = request.headers.get("Origin")
    if origin is not None and origin != f"{request.scheme}://{request.host}":
        return api_error(403, "forbidden_origin", "请求来源不匹配")
    try:
        return await handler(request)
    except web.HTTPException as exc:
        response = api_error(exc.status, f"http_{exc.status}", exc.reason)
        for header in ("Allow", "Upgrade", "Sec-WebSocket-Version"):
            if header in exc.headers:
                response.headers[header] = exc.headers[header]
        return response
    except Exception as exc:
        logger.warning("网页请求处理失败（%s）", type(exc).__name__)
        return api_error(500, "server_error", "服务暂时不可用")


class WebRoutes:
    def __init__(self, settings: Settings, conversation: Conversation) -> None:
        env = load_file_environment(settings.data_dir, "WEB_PASSWORD_HASH", "WEB_SESSION_SECRET")
        self.auth = WebAuth(env.get("WEB_PASSWORD_HASH", ""), env.get("WEB_SESSION_SECRET", ""))
        self.chat = WebChat(settings, conversation, self.auth)
        self.side_request = asyncio.Lock()
        self.cookie_flags = {"path": "/", "httponly": True, "secure": settings.web.secure_cookie, "samesite": "Strict"}

    async def recall(self, request: web.Request) -> web.Response:
        async def run(prompt, llm, body):
            chat = self.chat.conversation
            return await recall(chat.retriever, chat.card_id, prompt, llm, body)
        return await self._standalone(request, "recall", valid_recall, run, "试答")

    async def _standalone(self, request: web.Request, key: str, validate, generate, label: str) -> web.Response:
        session = self.auth.verify(request.cookies.get(COOKIE_NAME, ""))
        if session is None:
            return api_error(401, "unauthorized", "未登录")
        try:
            body = await request.json() if request.content_type == "application/json" else None
        except (ValueError, RecursionError):
            body = None
        if not validate(body):
            return api_error(400, f"invalid_{key}", f"{label}内容无效或太长")
        if self.side_request.locked():
            return api_error(429, f"{key}_busy", "上次请求尚未结束，请稍后再试")
        async with self.side_request:
            chat = self.chat.conversation
            chat.refresh_card()
            prompt = chat.prompt
            if not self.auth.active(session):
                return api_error(401, "unauthorized", "未登录")
            if body["card_id"] != self.chat.card_id:
                return api_error(409, "card_changed", f"角色已切换，请重新打开{label}")
            try:
                result = await generate(prompt, chat.llm, body)
            except RecallChanged:
                return api_error(409, "recall_changed", "记忆不可用或超出预算，请重新选择")
            except (LLMError, ValueError, RecursionError, TimeoutError):
                return api_error(502, f"{key}_failed", f"没收到有效的{label}回复，可以重试")
            chat.refresh_card()
            if not self.auth.active(session):
                return api_error(401, "unauthorized", "未登录")
            if prompt is not chat.prompt or body["card_id"] != self.chat.card_id:
                return api_error(409, "card_changed", f"角色已切换，请重新打开{label}")
            return web.json_response(result, headers=NO_STORE)

    async def import_card(self, request: web.Request) -> web.Response:
        if self.auth.verify(request.cookies.get(COOKIE_NAME, "")) is None:
            return api_error(401, "unauthorized", "未登录")
        if not self.chat.conversation.uses_managed_card:
            return api_error(409, "card_switch_unavailable", CARD_SWITCH_UNAVAILABLE)
        if request.content_type != "multipart/form-data":
            return api_error(400, "invalid_card", "请上传一个 card 文件字段")

        with TemporaryDirectory(prefix="web-card-") as directory:
            try:
                multipart = await request.multipart()
                part = await multipart.next()
                if not isinstance(part, BodyPartReader) or part.name != "card" or not part.filename:
                    return api_error(400, "invalid_card", "请上传一个 card 文件字段")
                suffix = Path(part.filename).suffix.lower()
                if suffix not in {".json", ".png"}:
                    return api_error(400, "invalid_card", "角色卡文件需要 .json 或 .png 后缀")
                path = Path(directory) / f"card{suffix}"
                size = 0
                # Streaming multipart parts bypass aiohttp's request.read() size limit.
                with path.open("wb") as upload:
                    while not part.at_eof():
                        chunk = await part.read_chunk()
                        size += len(chunk)
                        if size > MAX_CARD_BYTES:
                            return api_error(413, "http_413", "角色卡文件不能超过 10 MB")
                        upload.write(chunk)
                if await multipart.next() is not None:
                    return api_error(400, "invalid_card", "请上传一个 card 文件字段")
            except (ValueError, BadHttpMessage, RuntimeError, AssertionError):
                return api_error(400, "invalid_card", "角色卡上传格式无效")

            try:
                result = await self.chat.import_card(path)
            except ValueError as exc:
                message = str(exc)
                if "/" in message or "\\" in message:
                    message = "无法安装角色卡"
                return api_error(400, "invalid_card", message)
        return web.json_response(result, headers=NO_STORE)

    async def asset(self, request: web.Request) -> web.FileResponse:
        return web.FileResponse(
            STATIC_ROOT / (request.path.lstrip("/") or "index.html"),
            headers={"Cache-Control": "no-cache"},
        )


def create_app(settings: Settings, conversation: Conversation) -> web.Application:
    routes = WebRoutes(settings, conversation)
    app = web.Application(middlewares=[api_requests], client_max_size=8 * 1024)
    app.cleanup_ctx.append(routes.chat.run)
    app.on_shutdown.append(routes.chat.shutdown)
    add_auth_routes(app, routes.auth, routes.chat.user, routes.chat.close_peers, COOKIE_NAME, routes.cookie_flags)
    app.router.add_post("/api/cards", routes.import_card)
    app.router.add_post("/api/recall", routes.recall)
    app.router.add_get("/api/ws", routes.chat.websocket, allow_head=False)
    app.router.add_get("/", routes.asset)
    for name in STATIC_FILES:
        app.router.add_get(f"/{name}", routes.asset)
    return app


@asynccontextmanager
async def listen(settings: Settings, conversation: Conversation):
    runner = web.AppRunner(create_app(settings, conversation), access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, settings.web.host, settings.web.port).start()
        logger.info("网页服务已监听 %s:%d", settings.web.host, settings.web.port)
        yield
    finally:
        await runner.cleanup()
