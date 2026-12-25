import asyncio
import json
import logging
import re
import unicodedata
from collections import OrderedDict
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field, replace
from ipaddress import ip_address
from time import time

from aiohttp import WSMsgType, web

from app.clone.archive import PROACTIVE_KINDS, WEB_SENDER, CloneRecord, notification_record
from app.clone.conversation import CloneConversation, OwnerReplies
from app.clone.store import SentNotification
from app.clone.turnstile import MAX_TOKEN_CHARS, TurnstileVerifier
from app.clone.visitor_store import VisitorError, VisitorSession
from app.clone.visitors import clean_text
from app.config import load_file_environment
from app.core.messages import Message
from app.core.redact import redact_archive_text
from app.web.auth import WebAuth
from app.web.http import NO_STORE, add_auth_routes, api_error

logger = logging.getLogger(__name__)
COOKIE_NAME = "pa_clone_web_session"
COOKIE_PATH = "/clone/"
CARD_ID = "clone"
HISTORY_SIZE = 50
CLIENT_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")
INBOUND_PREFIX = "send-"
VISITOR_COOKIE = "pa_clone_visitor_session"
VISITOR_COOKIE_PATH = "/clone/api/visitor/"


def draft_input(body: object) -> tuple[str, str]:
    if not isinstance(body, dict) or body.keys() != {"scene", "intent"}:
        raise ValueError("请提供来信和你想说的意思")
    scene, intent = body["scene"], body["intent"]
    if (not isinstance(scene, str) or len(scene.strip()) > 600
            or not isinstance(intent, str) or not 1 <= len(intent.strip()) <= 300):
        raise ValueError("来信最多 600 字，你的意思需要 1 到 300 字")
    (scene + intent).encode("utf8")
    return scene.strip(), intent.strip()


def style_update(body: object) -> tuple[int, list[float] | None]:
    if (not isinstance(body, dict) or body.keys() != {"revision", "delta"}
            or type(body["revision"]) is not int or body["revision"] < 0):
        raise ValueError
    vector = body["delta"]
    if vector is not None and (
        not isinstance(vector, list) or len(vector) != 9
        or not all(type(v) in (int, float) and -1 <= v <= 1 for v in vector)
        or not 1e-12 < sum(v*v for v in vector) <= 1.000001
    ):
        raise ValueError
    return body["revision"], vector


def rehearsal_input(body: object) -> tuple[str, tuple[str, str] | None]:
    def field(value):
        if not isinstance(value, str) or not 1 <= len(value.strip()) <= 600:
            raise ValueError("来信和示范回复各需 1 到 600 个字符")
        value.encode("utf8")
        return value.strip()

    def fingerprint(text):
        return "".join(c for c in unicodedata.normalize("NFKC", text).casefold()
                       if not c.isspace() and not unicodedata.category(c).startswith("P"))

    if not isinstance(body, dict) or body.keys() - {"scene", "example"}:
        raise ValueError("试答只接收来信和可选的上题示范")
    scene = field(body.get("scene"))
    if "example" not in body:
        return scene, None
    example = body["example"]
    if not isinstance(example, dict) or example.keys() != {"scene", "reply"}:
        raise ValueError("请提供完整的上题示范")
    previous = field(example["scene"])
    if fingerprint(previous) == fingerprint(scene):
        raise ValueError("换个条件再测，避免把本题答案用作示范")
    return scene, (previous, field(example["reply"]))


def message_data(message: Message) -> dict:
    return {
        "id": f"{message.platform}:{message.message_id}", "card_id": CARD_ID,
        "role": "bot" if message.is_self else "user", "text": message.text, "ts": message.ts,
    }


@web.middleware
async def api_requests(request: web.Request, handler):
    origin = request.headers.get("Origin")
    if origin is not None and origin != f"{request.scheme}://{request.host}":
        return api_error(403, "forbidden_origin", "请求来源不匹配")
    try:
        return await handler(request)
    except VisitorError as exc:
        return api_error(exc.status, exc.code, exc.message, retry_after=exc.retry_after)
    except web.HTTPException as exc:
        response = api_error(exc.status, f"http_{exc.status}", exc.reason)
        for header in ("Allow", "Upgrade", "Sec-WebSocket-Version"):
            if header in exc.headers:
                response.headers[header] = exc.headers[header]
        return response
    except Exception as exc:
        logger.warning("分身网页请求失败（%s）", type(exc).__name__)
        return api_error(500, "server_error", "服务暂时不可用")


@dataclass(eq=False)
class Peer:
    socket: web.WebSocketResponse
    session: str
    outbox: asyncio.Queue[dict] = field(default_factory=lambda: asyncio.Queue(maxsize=64))
    writer: asyncio.Task | None = None

    def send(self, frame: dict) -> None:
        if self.socket.closed or self.writer is None or self.writer.done():
            return
        try:
            self.outbox.put_nowait(frame)
        except asyncio.QueueFull:
            self.writer.cancel()

    def error(self, code: str, message: str, *, client_id: str | None = None) -> None:
        frame = {"type": "error", "code": code, "message": message}
        if client_id is not None:
            frame["client_id"] = client_id
        self.send(frame)

    async def write(self, auth: WebAuth) -> None:
        try:
            while auth.active(self.session):
                frame = await self.outbox.get()
                if not auth.active(self.session):
                    break
                async with asyncio.timeout(5):
                    await self.socket.send_json(frame)
        except (ConnectionError, TimeoutError):
            pass
        finally:
            if not self.socket.closed:
                await self.socket.close(code=1001 if auth.active(self.session) else 4401, drain=False)


@dataclass(frozen=True)
class Submission:
    peer: Peer
    client_id: str
    message: Message

    def ack(self, ts: int) -> None:
        self.peer.send({
            "type": "ack", "client_id": self.client_id, "id": f"web:{self.message.message_id}", "ts": ts,
        })


class CloneWeb:
    def __init__(
        self, conversation: CloneConversation, auth: WebAuth, *, verify_turnstile: TurnstileVerifier | None = None,
    ) -> None:
        self.conversation = conversation
        self.auth = auth
        self.replies = (OwnerReplies(conversation, self._typing, self._live_error)
                        if conversation.settings.web.async_replies else None)
        self.visitor_chat = conversation.visitors
        self.visitor_store = self.visitor_chat.store
        self.visitor_config = self.visitor_store.config
        self.verify_turnstile = verify_turnstile
        if self.visitor_config.turnstile.enabled and verify_turnstile is None:
            raise ValueError("缺少分身 Turnstile 校验客户端，请检查 TURNSTILE_SECRET_KEY")
        self.user: dict[str, object] = {"name": conversation.settings.owner_name}
        if self.visitor_config.enabled:
            self.user["visitor_letters"] = True
        self.cards = [{"id": CARD_ID, "name": conversation.card.text("name")}]
        self.peers: set[Peer] = set()
        self.online_since: float | None = None
        self.wake = asyncio.Event()
        self.incoming: asyncio.Queue[Submission] = asyncio.Queue(maxsize=32)
        self.rehearsing = asyncio.Lock()
        self.receipts: OrderedDict[str, int] = OrderedDict()
        self.current: Submission | None = None
        self.typing = False
        self.cookie_flags = {
            "path": COOKIE_PATH, "httponly": True,
            "secure": conversation.settings.web.secure_cookie, "samesite": "Strict",
        }

    @classmethod
    def from_conversation(
        cls, conversation: CloneConversation, *, verify_turnstile: TurnstileVerifier | None = None,
    ) -> "CloneWeb":
        env = load_file_environment(conversation.settings.data_dir, "WEB_PASSWORD_HASH", "WEB_SESSION_SECRET")
        return cls(
            conversation, WebAuth(env.get("WEB_PASSWORD_HASH", ""), env.get("WEB_SESSION_SECRET", "")),
            verify_turnstile=verify_turnstile,
        )

    @property
    def connected_since(self) -> float | None:
        if any(not peer.socket.closed and self.auth.active(peer.session) for peer in self.peers):
            return self.online_since
        return None

    def _session(self, request: web.Request) -> str | None:
        return self.auth.verify(request.cookies.get(COOKIE_NAME, ""))

    async def rehearse(self, request: web.Request) -> web.Response:
        return await self._options(request, rehearsal_input, self.conversation.rehearse)

    async def draft(self, request: web.Request) -> web.Response:
        return await self._options(request, draft_input, self.conversation.draft)

    async def _options(self, request: web.Request, parse, generate) -> web.Response:
        session = self._session(request)
        if session is None:
            return api_error(401, "unauthorized", "未登录")
        if request.content_type != "application/json":
            return api_error(400, "invalid_trial", "需要 JSON 格式的来信")
        try:
            body = await request.clone(client_max_size=24 * 1024).json()
        except (ValueError, RecursionError, web.HTTPRequestEntityTooLarge):
            return api_error(400, "invalid_trial", "试答内容过长或格式不正确")
        try:
            arguments = parse(body)
        except UnicodeError:
            return api_error(400, "invalid_trial", "试答含有无效字符")
        except ValueError as exc:
            return api_error(400, "invalid_trial", str(exc))
        if not self.auth.active(session):
            return api_error(401, "unauthorized", "登录已失效")
        if self.rehearsing.locked():
            return api_error(429, "busy", "请等上一组试答完成")
        async with self.rehearsing:
            try:
                replies = await generate(*arguments)
            except Exception:
                return api_error(502, "trial_failed", "未得到完整试答，请重试")
        if not self.auth.active(session):
            return api_error(401, "unauthorized", "登录已失效")
        return web.json_response({"replies": replies}, headers=NO_STORE)

    async def writing_style(self, request: web.Request) -> web.Response:
        session = self._session(request)
        if session is None:
            return api_error(401, "unauthorized", "未登录")
        args = ()
        if request.method == "POST":
            try:
                args = style_update(await request.json() if request.content_type == "application/json" else None)
            except (ValueError, RecursionError):
                return api_error(400, "invalid_feedback", "写法反馈无效")
        if not self.auth.active(session):
            return api_error(401, "unauthorized", "登录已失效")
        state = await asyncio.to_thread(self.conversation.store.draft_style, *args)
        if not self.auth.active(session):
            return api_error(401, "unauthorized", "登录已失效")
        if state is None:
            return api_error(409, "style_changed", "别处更新了写法，请重新打开")
        return web.json_response(state, headers=NO_STORE)

    def _require_visitors(self) -> None:
        if not self.visitor_config.enabled:
            raise VisitorError(503, "visitors_disabled", "访客聊天暂未开放")

    @staticmethod
    async def _letter_body(request: web.Request) -> dict:
        if request.content_type == "application/json":
            with suppress(ValueError, RecursionError, web.HTTPRequestEntityTooLarge):
                data = await request.clone(client_max_size=6144).json()
                if isinstance(data, dict):
                    return data
        raise VisitorError(400, "invalid_letter", "需要有效的信封或收信操作")

    async def inbox(self, request: web.Request) -> web.Response:
        session = self._session(request)
        if session is None:
            return api_error(401, "unauthorized", "未登录")
        self._require_visitors()
        change = await self._letter_body(request) if request.method == "POST" else None
        if not self.auth.active(session):
            return api_error(401, "unauthorized", "登录已失效")
        result = self.visitor_store.inbox(self._visitor_now(), change)
        if change and "remove" in change:
            self._broadcast({"type": "letters", "count": result["total"]})
        return web.json_response(result, headers=NO_STORE)

    async def visitor_letter(self, request: web.Request) -> web.Response:
        self._require_visitors()
        cookie = request.cookies.get(VISITOR_COOKIE, "")
        self.visitor_store.session(cookie, self._visitor_now())
        body = await self._letter_body(request)
        now = self._visitor_now()
        session = self.visitor_store.session(cookie, now)
        self.visitor_store.letter(session, body, now)
        if self.peers:
            self._broadcast({"type": "letters", "count": self.visitor_store.letter_count(now)})
        current = self.visitor_store.session(cookie, now)
        return self._visitor_response(cookie, self._visitor_state(current))

    def _visitor_state(self, session: VisitorSession) -> dict:
        return {
            "visitor_id": session.visitor_id, "remaining": self.visitor_store.remaining(session.sent_count),
            **self.visitor_store.letter_status(session.visitor_id),
        }

    def _visitor_now(self) -> float:
        return self.conversation.clock().timestamp()

    def _visitor_response(self, cookie: str, data: dict) -> web.Response:
        response = web.json_response(data, headers=NO_STORE)
        response.set_cookie(
            VISITOR_COOKIE, cookie, **(self.cookie_flags | {"path": VISITOR_COOKIE_PATH}),
            max_age=self.visitor_config.idle_timeout_seconds,
        )
        return response

    @staticmethod
    def _visitor_ip(request: web.Request) -> str:
        for address in (request.headers.get("CF-Connecting-IP"), request.remote):
            if address:
                with suppress(ValueError):
                    ip = ip_address(address.strip())
                    return str(getattr(ip, "ipv4_mapped", None) or ip)
        return ""

    async def visitor_config_response(self, request: web.Request) -> web.Response:
        config = self.visitor_config
        return web.json_response({
            "enabled": config.enabled, "display_name": self.cards[0]["name"],
            **({"async_replies": True} if self.replies else {}),
            "turnstile": {
                "enabled": config.turnstile.enabled,
                "site_key": config.turnstile.site_key if config.turnstile.enabled else "",
            },
            "max_message_chars": config.max_message_chars, "max_messages": config.max_messages,
        }, headers=NO_STORE)

    async def visitor_session(self, request: web.Request) -> web.Response:
        self._require_visitors()
        now = self._visitor_now()
        cookie = request.cookies.get(VISITOR_COOKIE, "")
        try:
            session = self.visitor_store.session(cookie, now)
        except VisitorError as exc:
            if exc.code not in ("no_session", "session_expired"):
                raise
        else:
            self.visitor_store.touch(session.visitor_id, now)
            return self._visitor_response(cookie, self._visitor_state(session))

        ip = self._visitor_ip(request)
        challenge = None
        if self.visitor_config.turnstile.enabled:
            self.visitor_store.check_ip(ip, now)
            body = None
            if request.content_type == "application/json":
                with suppress(ValueError, RecursionError, web.HTTPRequestEntityTooLarge):
                    body = await request.json()
            token = body.get("token") if isinstance(body, dict) else None
            verified = False
            if isinstance(token, str) and token.isascii() and token.strip() and len(token) <= MAX_TOKEN_CHARS:
                try:
                    verified = await self.verify_turnstile(token, ip)
                except Exception:
                    pass
            if verified is not True:
                raise VisitorError(403, "turnstile_failed", "访客验证失败，请重新验证")
            challenge = token
        session, cookie = self.visitor_store.start(ip, self._visitor_now(), challenge)
        return self._visitor_response(cookie, self._visitor_state(session))

    async def visitor_history(self, request: web.Request) -> web.Response:
        self._require_visitors()
        now = self._visitor_now()
        cookie = request.cookies.get(VISITOR_COOKIE, "")
        session = self.visitor_store.session(cookie, now)
        messages = [
            message for turn in self.visitor_store.turns(session.visitor_id) for message in turn.messages()
        ]
        self.visitor_store.touch(session.visitor_id, now)
        return self._visitor_response(cookie, {
            "messages": messages, "remaining": self.visitor_store.remaining(session.sent_count),
            **(self.visitor_chat.status(session) if self.replies else {}),
        })

    async def visitor_messages(self, request: web.Request) -> web.Response:
        self._require_visitors()
        cookie = request.cookies.get(VISITOR_COOKIE, "")
        self.visitor_store.session(cookie, self._visitor_now())
        limit = self.visitor_config.max_message_chars
        body = None
        if request.content_type == "application/json":
            # Escaped supplementary Unicode characters can take twelve bytes in JSON.
            sized = request.clone(client_max_size=max(8192, limit * 12 + 2048))
            with suppress(ValueError, RecursionError, web.HTTPRequestEntityTooLarge):
                body = await sized.json()
        session = self.visitor_store.session(cookie, self._visitor_now())
        client_id = body.get("client_id") if isinstance(body, dict) else None
        raw = body.get("text") if isinstance(body, dict) else None
        text = clean_text(raw) if isinstance(raw, str) else ""
        try:
            if not isinstance(client_id, str) or not CLIENT_ID.fullmatch(client_id) or not 1 <= len(text) <= limit:
                raise VisitorError(400, "invalid_message", f"消息需要有效的 client_id 和 1 到 {limit} 个字符")
            if self.replies:
                remaining = self.visitor_chat.enqueue(session, client_id, text)
                return self._visitor_response(cookie, {
                    "client_id": client_id, "remaining": remaining, **self.visitor_chat.status(session),
                })
            result = await self.visitor_chat.send(session, client_id, text)
        except VisitorError as exc:
            logger.info("访客消息（id=%s, chars=%d, status=%d）", session.visitor_id, len(text), exc.status)
            raise
        reply = result.turn.messages()[-1]
        logger.info(
            "访客消息（id=%s, chars=%d, reply_chars=%d, status=200）",
            session.visitor_id, len(text), len(reply["text"]),
        )
        return self._visitor_response(cookie, {"client_id": client_id, "reply": reply, "remaining": result.remaining})

    async def _close_peers(self, session: str | None = None, *, code: int = 4401) -> None:
        await asyncio.gather(*(
            peer.socket.close(code=code, drain=False) for peer in self.peers
            if session is None or peer.session == session
        ), return_exceptions=True)

    async def shutdown(self, app: web.Application) -> None:
        await self._close_peers(code=1001)

    def _broadcast(self, frame: dict) -> None:
        for peer in self.peers:
            if self.auth.active(peer.session):
                peer.send(frame)

    def publish(self, notification: SentNotification) -> None:
        self._broadcast({"type": "message", **message_data(notification_record(notification, WEB_SENDER))})

    def _on_archived(self, message: CloneRecord) -> None:
        if message.platform not in ("web", "qq"):
            return
        submission = self.current
        if (submission is not None and message.platform == "web" and not message.is_self
                and submission.message.message_id == message.message_id):
            self.receipts[message.message_id] = message.ts
            if len(self.receipts) > self.conversation.settings.seen_limit:
                self.receipts.popitem(last=False)
            submission.ack(message.ts)
        self._broadcast({"type": "message", **message_data(message)})

    def _typing_frame(self) -> dict:
        return {"type": "typing", "card_id": CARD_ID, "on": self.typing}

    def _typing(self, on: bool):
        self.typing = on
        self._broadcast(self._typing_frame())

    def _live_error(self):
        self._broadcast({"type": "error", "code": "reply_failed", "message": "消息已保存，回复生成失败"})

    async def _reply(self) -> None:
        while True:
            submission = await self.incoming.get()
            if not self.auth.active(submission.peer.session):
                continue
            message = submission.message
            if message.message_id in self.receipts:
                submission.ack(self.receipts[message.message_id])
                continue
            self.current = submission
            if self.replies:
                try:
                    self.replies.receive(message)
                except Exception as exc:
                    logger.warning("分身消息接收失败（%s）", type(exc).__name__)
                    submission.peer.error("send_failed", "消息发送失败", client_id=submission.client_id)
                finally:
                    self.current = None
                continue
            self.typing = True
            self._broadcast(self._typing_frame())
            try:
                await self.conversation.respond_batch((message,), authorized=lambda: self.auth.active(
                    submission.peer.session,
                ))
            except Exception as exc:
                logger.warning("分身网页私聊失败（%s）", type(exc).__name__)
                if message.message_id in self.receipts:
                    submission.peer.error("reply_failed", "消息已保存，回复生成失败")
                else:
                    submission.peer.error("send_failed", "消息发送失败", client_id=submission.client_id)
            finally:
                self.current = None
                self.typing = False
                self._broadcast(self._typing_frame())

    def _restore_receipts(self) -> OrderedDict[str, int]:
        receipts: dict[str, int] = {}
        for message in self.conversation.archive.recent_private_messages(platforms=("web",)):
            if message.kind == "chat" and not message.is_self and message.message_id.startswith(INBOUND_PREFIX):
                receipts.setdefault(message.message_id, message.ts)
                if len(receipts) >= self.conversation.settings.seen_limit:
                    break
        return OrderedDict(reversed(receipts.items()))

    async def run(self, app: web.Application):
        self.receipts = await asyncio.to_thread(self._restore_receipts)
        self.conversation.on_archived = self._on_archived
        worker = asyncio.create_task(self._reply())
        try:
            yield
        finally:
            self.conversation.on_archived = None
            worker.cancel()
            if self.replies:
                await self.replies.live.close()
            await self.visitor_chat.close()
            with suppress(asyncio.CancelledError):
                await worker

    def _history(self, before: str | None, pending: list[SentNotification]) -> dict | None:
        pending_records = [replace(
            notification_record(item, WEB_SENDER), text=redact_archive_text(item.body),
        ) for item in reversed(pending)]
        records = sorted(
            (*self.conversation.archive.recent_private_messages(platforms=("qq", "web")), *pending_records),
            key=lambda message: message.ts, reverse=True,
        )
        found = before is None
        messages = []
        seen = set()
        for message in records:
            if message.kind != "chat" and not (message.is_self and message.kind in PROACTIVE_KINDS):
                continue
            data = message_data(message)
            identifier = data["id"]
            if identifier in seen:
                continue
            seen.add(identifier)
            if not found:
                found = identifier == before
            elif len(messages) == HISTORY_SIZE:
                return {"type": "history", "card_id": CARD_ID, "messages": messages[::-1], "has_more": True}
            else:
                messages.append(data)
        if found:
            return {"type": "history", "card_id": CARD_ID, "messages": messages[::-1], "has_more": False}
        return None

    def _send(self, peer: Peer, frame: dict) -> None:
        client_id, text = frame.get("client_id"), frame.get("text")
        if not isinstance(client_id, str) or not CLIENT_ID.fullmatch(client_id):
            peer.error("invalid_send", "消息缺少有效的 client_id")
            return
        text = text.strip() if isinstance(text, str) else ""
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:
            text = ""
        if not 1 <= len(text) <= 8000:
            peer.error("invalid_send", "消息需包含 1 到 8000 个字符", client_id=client_id)
            return
        message = Message(
            "clone", "web", "private", self.conversation.owner_id, INBOUND_PREFIX + client_id,
            text, int(self.conversation.clock().timestamp()), False,
        )
        try:
            self.incoming.put_nowait(Submission(peer, client_id, message))
        except asyncio.QueueFull:
            peer.error("busy", "待发送消息过多，请稍后重试", client_id=client_id)

    async def _handle(self, peer: Peer, raw: str) -> None:
        frame = None
        with suppress(ValueError, RecursionError):
            frame = json.loads(raw)
        if not isinstance(frame, dict):
            peer.error("invalid_frame", "需要 JSON 对象")
            return
        kind = frame.get("type")
        if kind == "ping":
            peer.send({"type": "pong"})
        elif kind == "send":
            self._send(peer, frame)
        elif kind == "switch_card":
            peer.error("card_switch_unavailable", "分身只使用一张角色卡")
        elif kind == "history":
            before = frame.get("before")
            if frame.get("card_id") != CARD_ID:
                peer.error("inactive_card", "只能读取分身角色卡的历史")
            elif before is not None and (not isinstance(before, str) or not before):
                peer.error("invalid_cursor", "历史游标无效")
            else:
                pending = self.conversation.store.pending_web_notifications()
                history = await asyncio.to_thread(self._history, before, pending)
                if history is None:
                    peer.error("invalid_cursor", "找不到历史游标")
                else:
                    peer.send(history)
        else:
            peer.error("unknown_type", "不支持此消息类型")

    async def websocket(self, request: web.Request) -> web.WebSocketResponse:
        session = self._session(request)
        socket = web.WebSocketResponse(heartbeat=25, timeout=2, max_msg_size=64 * 1024, compress=False)
        await socket.prepare(request)
        if session is None or not self.auth.active(session):
            await socket.close(code=4401, drain=False)
            return socket
        peer = Peer(socket, session)
        peer.writer = asyncio.create_task(peer.write(self.auth))
        if self.connected_since is None:
            self.online_since = self.conversation.clock().timestamp()
        self.peers.add(peer)
        ready = {"type": "ready", "user": self.user, "cards": self.cards, "active_card": CARD_ID, "bot_online": True}
        if self.visitor_config.enabled:
            ready["letter_count"] = self.visitor_store.letter_count(self._visitor_now())
        peer.send(ready)
        if self.typing:
            peer.send(self._typing_frame())
        self.wake.set()
        try:
            async with asyncio.timeout(self.auth.sessions[session] - time()):
                async for frame in socket:
                    if not self.auth.active(session):
                        await socket.close(code=4401, drain=False)
                        break
                    if frame.type is WSMsgType.TEXT:
                        await self._handle(peer, frame.data)
                    elif frame.type is WSMsgType.BINARY:
                        peer.error("invalid_frame", "需要 JSON 文本帧")
        except TimeoutError:
            await socket.close(code=4401, drain=False)
        except Exception as exc:
            logger.warning("分身网页连接失败（%s）", type(exc).__name__)
            await socket.close(code=1011, drain=False)
        finally:
            self.peers.discard(peer)
            peer.writer.cancel()
            with suppress(asyncio.CancelledError):
                await peer.writer
        return socket

    def create_app(self) -> web.Application:
        app = web.Application(middlewares=[api_requests], client_max_size=8 * 1024)
        app.cleanup_ctx.append(self.run)
        app.on_shutdown.append(self.shutdown)
        add_auth_routes(app, self.auth, self.user, self._close_peers, COOKIE_NAME, self.cookie_flags)
        app.router.add_post("/api/rehearse", self.rehearse)
        app.router.add_post("/api/draft", self.draft)
        app.router.add_get("/api/writing-style", self.writing_style, allow_head=False)
        app.router.add_post("/api/writing-style", self.writing_style)
        app.router.add_get("/api/letters", self.inbox, allow_head=False)
        app.router.add_post("/api/letters", self.inbox)
        app.router.add_get("/api/ws", self.websocket, allow_head=False)
        app.router.add_get("/api/visitor/config", self.visitor_config_response)
        app.router.add_post("/api/visitor/session", self.visitor_session)
        app.router.add_get("/api/visitor/history", self.visitor_history)
        app.router.add_post("/api/visitor/messages", self.visitor_messages)
        app.router.add_post("/api/visitor/letter", self.visitor_letter)
        return app

    @asynccontextmanager
    async def listen(self):
        settings = self.conversation.settings.web
        runner = web.AppRunner(self.create_app(), access_log=None)
        await runner.setup()
        try:
            await web.TCPSite(runner, settings.host, settings.port).start()
            logger.info("分身网页服务已监听 %s:%d", settings.host, settings.port)
            yield
        finally:
            await runner.cleanup()
