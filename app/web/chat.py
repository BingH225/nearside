import asyncio
import json
import logging
import re
from collections import OrderedDict
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from time import time

from aiohttp import WSMsgType, web

from app.config import Settings
from app.core.archive import PRIVATE_CHAT_PLATFORMS
from app.core.messages import Message, is_authorized, is_qq_system_message
from app.inner.conversation import CardChangedError, Conversation, PrivateReplies
from app.memory.data_repository import _load_card, list_cards, update_card
from app.web.auth import COOKIE_NAME, WebAuth

logger = logging.getLogger(__name__)
UNMANAGED_CARD_ID = "inner"
HISTORY_SIZE = 50
MAX_MESSAGE_CHARS = 8000
CLIENT_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")
INBOUND_PREFIX = "send-"
CARD_SWITCH_UNAVAILABLE = "当前服务使用临时角色卡或单卡配置"


def message_id(message: Message) -> str:
    return f"{message.platform}:{message.message_id}"


def message_frame(message: Message) -> dict:
    return {
        "type": "message", "id": message_id(message), "card_id": message.card_id or UNMANAGED_CARD_ID,
        "role": "bot" if message.is_self else "user", "text": message.text, "ts": message.ts,
    }


@dataclass(eq=False)
class Peer:
    socket: web.WebSocketResponse
    session: str
    outbox: asyncio.Queue[dict] = field(default_factory=lambda: asyncio.Queue(maxsize=64))
    writer: asyncio.Task | None = None

    def send(self, frame: dict) -> None:
        if self.socket.closed:
            return
        try:
            self.outbox.put_nowait(frame)
        except asyncio.QueueFull:
            if self.writer is not None:
                self.writer.cancel()

    def error(self, code: str, message: str, *, client_id: str | None = None) -> None:
        frame = {"type": "error", "code": code, "message": message}
        if client_id is not None:
            frame["client_id"] = client_id
        self.send(frame)

    async def write(self) -> None:
        try:
            while True:
                frame = await self.outbox.get()
                async with asyncio.timeout(5):
                    await self.socket.send_json(frame)
        except (ConnectionError, TimeoutError):
            pass
        finally:
            if not self.socket.closed:
                await self.socket.close(drain=False)


@dataclass(frozen=True)
class Submission:
    peer: Peer
    client_id: str
    text: str
    card_id: str | None
    ts: int
    arrived_at: float

    @property
    def archive_id(self) -> str:
        return INBOUND_PREFIX + self.client_id

    def ack(self, ts: int) -> None:
        self.peer.send({"type": "ack", "client_id": self.client_id, "id": f"web:{self.archive_id}", "ts": ts})


Batch = dict[str, dict[Peer, Submission]]


class WebChat:
    def __init__(self, settings: Settings, conversation: Conversation, auth: WebAuth) -> None:
        if conversation.archive is None:
            raise ValueError("网页私聊需要启用归档")
        self.settings = settings
        self.conversation = conversation
        self.auth = auth
        self.archive = conversation.archive
        self.user = {"name": settings.user_name}
        self.peers: set[Peer] = set()
        self.incoming: asyncio.Queue[Submission] = asyncio.Queue(maxsize=32)
        self.receipts: OrderedDict[str, int] = OrderedDict()
        self.current: Batch = {}
        self._worker: asyncio.Task | None = None
        self.replies: PrivateReplies | None = None
        self._card_import_lock = asyncio.Lock()
        self.typing = False

    @property
    def card_id(self) -> str:
        return self.conversation.card_id or UNMANAGED_CARD_ID

    def _visible(self, message: Message) -> bool:
        return (
            message.bot == "inner" and message.platform in PRIVATE_CHAT_PLATFORMS
            and message.chat_type == "private"
            and (message.is_self or is_authorized(message, self.conversation.owner_id))
            and not is_qq_system_message(message, self.settings.qq_system_texts)
        )

    def _restore_receipts(self) -> OrderedDict[str, int]:
        receipts: dict[str, int] = {}
        for message in self.archive.recent_private_messages(platforms=("web",)):
            if not message.is_self and self._visible(message) and message.message_id.startswith(INBOUND_PREFIX):
                receipts.setdefault(message.message_id, message.ts)
                if len(receipts) >= self.settings.seen_limit:
                    break
        return OrderedDict(reversed(receipts.items()))

    async def run(self, app: web.Application):
        self.receipts = await asyncio.to_thread(self._restore_receipts)
        self.conversation.on_archived = self._on_archived
        self.conversation.on_typing = self._on_typing
        self.conversation.on_card_changed = self._on_card_changed
        self._worker = asyncio.create_task(self._reply())
        try:
            yield
        finally:
            await self._stop_worker()
            self.conversation.on_archived = None
            self.conversation.on_typing = None
            self.conversation.on_card_changed = None
            while not self.incoming.empty():
                self.incoming.get_nowait()

    async def _stop_worker(self) -> None:
        if self.replies:
            await self.replies.live.close()
            self.replies = None
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker

    async def shutdown(self, app: web.Application) -> None:
        await self._stop_worker()
        await self.close_peers(code=1001)

    async def close_peers(self, session: str | None = None, *, code: int = 4401) -> None:
        await asyncio.gather(*(
            peer.socket.close(code=code, drain=False) for peer in self.peers
            if session is None or peer.session == session
        ), return_exceptions=True)

    def _broadcast(self, frame: dict) -> None:
        for peer in self.peers:
            if self.auth.active(peer.session):
                peer.send(frame)

    def _typing_frame(self) -> dict:
        return {"type": "typing", "card_id": self.card_id, "on": self.typing}

    def _on_typing(self, on: bool) -> None:
        self.typing = on
        self._broadcast(self._typing_frame())

    def _on_card_changed(self, card_id: str) -> None:
        self._cancel_live()
        self._broadcast({"type": "card_switched", "active_card": card_id})

    async def _cards(self) -> list[dict]:
        if self.conversation.uses_managed_card:
            cards = await asyncio.to_thread(list_cards, self.settings.data_dir)
            return [{"id": card_id, "name": name} for card_id, name, _ in cards]
        return [{"id": self.card_id, "name": self.conversation.prompt.card.text("name")}]

    async def import_card(self, source: Path) -> dict:
        async with self._card_import_lock:
            card = await asyncio.to_thread(_load_card, source)
            name = " ".join(card.text("name").split())
            previous = await self._cards()
            existing_id = next((item["id"] for item in previous if item["name"] == name), None)
            card_id, name, _ = await asyncio.to_thread(update_card, self.settings.data_dir, source, existing_id)
            cards = await self._cards()
            self._broadcast({"type": "cards", "cards": cards})
            return {
                "card": {"id": card_id, "name": name},
                "created": all(item["id"] != card_id for item in previous),
                "cards": cards,
            }

    def _on_archived(self, message: Message) -> None:
        if not self._visible(message):
            return
        if message.platform == "web" and not message.is_self:
            submissions = self.current.pop(message.message_id, {})
            if submissions:
                self.receipts[message.message_id] = message.ts
                if len(self.receipts) > self.settings.seen_limit:
                    self.receipts.popitem(last=False)
                for submission in submissions.values():
                    submission.ack(message.ts)
        self._broadcast(message_frame(message))

    def _new_submission(self, submission: Submission) -> bool:
        if not self.auth.active(submission.peer.session):
            return False
        ts = self.receipts.get(submission.archive_id)
        if ts is not None:
            submission.ack(ts)
            return False
        return True

    def _message(self, submission: Submission) -> Message:
        return Message(
            "inner", "web", "private", self.conversation.owner_id, submission.archive_id,
            submission.text, submission.ts, False,
        )

    def _immediate(self, submission: Submission) -> bool:
        return self.conversation.is_immediate(self._message(submission), card_id=submission.card_id)

    async def _collect_batch(
        self, batch: Batch, first: Submission, initial_wait: float,
    ) -> tuple[Submission | None, bool, float]:
        window = self.settings.web.merge_window
        clock = asyncio.get_running_loop().time
        cap = first.arrived_at + window.max_wait_seconds
        deadline = min(cap, first.arrived_at + initial_wait)
        last_arrival = first.arrived_at
        following = None
        following_is_immediate = False
        reason = "关闭"
        try:
            while True:
                try:
                    submission = self.incoming.get_nowait()
                except asyncio.QueueEmpty:
                    if clock() >= deadline:
                        reason = "达到上限" if deadline == cap else "到期"
                        break
                    try:
                        async with asyncio.timeout_at(deadline):
                            submission = await self.incoming.get()
                    except TimeoutError:
                        continue
                if not self._new_submission(submission):
                    continue
                # Judge queued messages by arrival time, even after a previous reply ran long.
                if submission.arrived_at >= deadline:
                    following = submission
                    reason = "达到上限" if deadline == cap else "到期"
                    break
                if submission.card_id != first.card_id:
                    following, reason = submission, "换卡"
                    break
                if submission.archive_id in batch:
                    batch[submission.archive_id].setdefault(submission.peer, submission)
                    continue
                if self._immediate(submission):
                    following, reason = submission, "即时消息"
                    following_is_immediate = True
                    break
                batch[submission.archive_id] = {submission.peer: submission}
                last_arrival = submission.arrived_at
                deadline = min(cap, last_arrival + window.continue_wait_seconds)
        finally:
            logger.info(
                "网页私聊合并 条数=%d 等待=%.3f秒 原因=%s", len(batch), clock() - first.arrived_at, reason,
            )
        return following, following_is_immediate, last_arrival

    def _collect_followups(
        self, first: Submission,
    ) -> tuple[Batch, Submission | None, float | None]:
        cap = first.arrived_at + self.settings.web.merge_window.max_wait_seconds
        batch: Batch = {}
        last_arrival = None
        while True:
            try:
                following = self.incoming.get_nowait()
            except asyncio.QueueEmpty:
                following = None
                break
            if self._new_submission(following):
                if following.arrived_at >= cap or following.card_id != first.card_id or self._immediate(following):
                    break
                batch.setdefault(following.archive_id, {}).setdefault(following.peer, following)
                last_arrival = following.arrived_at
        if batch:
            logger.info("网页私聊回复发出前合并补充 条数=%d", len(batch))
        return batch, following, last_arrival

    def _cancel_live(self) -> None:
        if self.replies:
            self.replies.live.stop()
            self.replies = None

    def _live_error(self):
        self._broadcast({"type": "error", "code": "reply_failed", "message": "消息已保存，回复生成失败"})

    async def _live_reply(self) -> None:
        while True:
            item = await self.incoming.get()
            if not self._new_submission(item):
                continue
            if self._immediate(item):
                self._cancel_live()
                await self._respond({item.archive_id: {item.peer: item}}, item.card_id)
                continue
            try:
                async with self.conversation.card_switch_lock, self.conversation._lock:
                    self.conversation.refresh_card()
                    if item.card_id != self.conversation.card_id:
                        raise CardChangedError
                    if not self.auth.active(item.peer.session):
                        continue
                    if not self.replies:
                        self.replies = PrivateReplies(self.conversation, self._on_typing, self._live_error)
                    self.current = {item.archive_id: {item.peer: item}}
                    self.replies.receive(self._message(item))
            except CardChangedError:
                item.peer.error("card_changed", "当前角色卡已切换，请重新发送", client_id=item.client_id)
            except Exception as exc:
                logger.warning("网页消息接收失败（%s）", type(exc).__name__)
                item.peer.error("send_failed", "消息发送失败", client_id=item.client_id)
            finally:
                self.current = {}

    async def _reply(self) -> None:
        if self.settings.web.async_replies:
            return await self._live_reply()
        window = self.settings.web.merge_window
        following, following_is_immediate = None, False
        last_arrival = None
        while True:
            submission = following or await self.incoming.get()
            immediate = following_is_immediate
            following, following_is_immediate = None, False
            if not self._new_submission(submission):
                continue
            batch = {submission.archive_id: {submission.peer: submission}}
            quiet = last_arrival is None or submission.arrived_at > last_arrival + window.quiet_gap_seconds
            last_arrival = submission.arrived_at
            merge = window.enabled and not immediate and not self._immediate(submission)
            if merge:
                wait = window.quiet_wait_seconds if quiet else window.active_wait_seconds
                try:
                    following, following_is_immediate, last_arrival = await self._collect_batch(batch, submission, wait)
                except asyncio.CancelledError:
                    # A restarted server invalidates the old browser session and its pending sends.
                    await self._respond(batch, submission.card_id)
                    raise
            def followups() -> Batch:
                nonlocal following, last_arrival
                if following is not None:
                    return {}
                additions, following, latest = self._collect_followups(submission)
                if latest is not None:
                    last_arrival = latest
                return additions

            await self._respond(batch, submission.card_id, followups=followups if merge else None)

    async def _respond(
        self, batch: Batch, card_id: str | None, *, followups: Callable[[], Batch] | None = None,
    ) -> None:
        active: Batch = {}

        def accept(additions: Batch) -> list[Message]:
            messages = []
            for archive_id, submissions in additions.items():
                peers = {peer: item for peer, item in submissions.items() if self.auth.active(peer.session)}
                if peers:
                    active[archive_id] = self.current[archive_id] = peers
                    messages.append(self._message(next(iter(peers.values()))))
            return messages

        def collect_followups() -> list[Message]:
            return accept(followups()) if followups is not None else []

        try:
            async with self.conversation.card_switch_lock:
                messages = accept(batch)
                if messages:
                    await self.conversation.respond_batch(
                        messages, expected_card_id=card_id, collect_followups=collect_followups if followups else None,
                    )
        except CardChangedError:
            for submissions in active.values():
                for submission in submissions.values():
                    submission.peer.error("card_changed", "当前角色卡已切换，请重新发送", client_id=submission.client_id)
        except Exception as exc:
            logger.warning("网页私聊处理失败（%s）", type(exc).__name__)
            for archive_id, submissions in active.items():
                accepted = archive_id not in self.current
                for submission in submissions.values():
                    submission.peer.error(
                        "reply_failed" if accepted else "send_failed",
                        "消息已保存，回复生成失败" if accepted else "消息发送失败",
                        client_id=None if accepted else submission.client_id,
                    )
        finally:
            self.current = {}

    def _history(self, card_id: str, before: str | None) -> tuple[list[dict], bool] | None:
        messages = []
        found = before is None
        seen = set()
        for message in self.archive.recent_private_messages(platforms=PRIVATE_CHAT_PLATFORMS, chronological=True):
            if (message.card_id or UNMANAGED_CARD_ID) != card_id or not self._visible(message):
                continue
            identifier = message_id(message)
            if identifier in seen:
                continue
            seen.add(identifier)
            if not found:
                found = identifier == before
            elif len(messages) == HISTORY_SIZE:
                return list(reversed(messages)), True
            else:
                frame = message_frame(message)
                del frame["type"]
                messages.append(frame)
        return (list(reversed(messages)), False) if found else None

    def _queue_message(self, peer: Peer, frame: dict) -> None:
        client_id, text = frame.get("client_id"), frame.get("text")
        if not isinstance(client_id, str) or not CLIENT_ID.fullmatch(client_id):
            peer.error("invalid_send", "消息缺少有效的 client_id")
            return
        text = text.strip() if isinstance(text, str) else ""
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:
            text = ""
        if not 1 <= len(text) <= MAX_MESSAGE_CHARS:
            peer.error("invalid_send", "消息需包含 1 到 8000 个字符", client_id=client_id)
            return
        try:
            arrived_at = asyncio.get_running_loop().time()
            self.incoming.put_nowait(Submission(
                peer, client_id, text, self.conversation.card_id, int(time()), arrived_at,
            ))
        except asyncio.QueueFull:
            peer.error("busy", "待发送消息过多，请稍后重试", client_id=client_id)

    async def _switch_card(self, peer: Peer, card_id: object) -> None:
        if not self.conversation.uses_managed_card:
            peer.error("card_switch_unavailable", CARD_SWITCH_UNAVAILABLE)
            return
        if not isinstance(card_id, str):
            peer.error("unknown_card", "角色卡不存在")
            return
        try:
            if card_id != self.card_id:
                self._cancel_live()
            changed = await self.conversation.switch_card(card_id)
        except (OSError, ValueError) as exc:
            logger.warning("网页切换角色卡失败（%s）", type(exc).__name__)
            peer.error("card_switch_failed", "无法启用该角色卡")
        else:
            if not changed:
                self._on_card_changed(self.card_id)

    async def _handle(self, peer: Peer, raw: str) -> None:
        try:
            frame = json.loads(raw)
        except (ValueError, RecursionError):
            frame = None
        if not isinstance(frame, dict):
            peer.error("invalid_frame", "需要 JSON 对象")
            return
        kind = frame.get("type")
        if kind == "send":
            self._queue_message(peer, frame)
        elif kind == "composing":
            return  # Compatibility with an open page from the previous release.
        elif kind == "history":
            self.conversation.refresh_card()
            card_id, before = frame.get("card_id"), frame.get("before")
            if card_id != self.card_id:
                peer.error("inactive_card", "只能读取当前角色卡的历史")
            elif before is not None and (not isinstance(before, str) or not before):
                peer.error("invalid_cursor", "历史游标无效")
            else:
                history = await asyncio.to_thread(self._history, card_id, before)
                if history is None:
                    peer.error("invalid_cursor", "找不到历史游标")
                else:
                    messages, has_more = history
                    peer.send({"type": "history", "card_id": card_id, "messages": messages, "has_more": has_more})
        elif kind == "switch_card":
            await self._switch_card(peer, frame.get("card_id"))
        elif kind == "ping":
            peer.send({"type": "pong"})
        else:
            peer.error("unknown_type", "不支持此消息类型")

    async def websocket(self, request: web.Request) -> web.WebSocketResponse:
        session = self.auth.verify(request.cookies.get(COOKIE_NAME, ""))
        socket = web.WebSocketResponse(heartbeat=25, timeout=2, max_msg_size=64 * 1024, compress=False)
        await socket.prepare(request)
        if session is None or not self.auth.active(session):
            await socket.close(code=4401, drain=False)
            return socket
        try:
            self.conversation.refresh_card()
            cards = await self._cards()
        except (OSError, ValueError) as exc:
            logger.warning("网页读取角色卡失败（%s）", type(exc).__name__)
            await socket.close(code=1011, drain=False)
            return socket
        if not self.auth.active(session):
            await socket.close(code=4401, drain=False)
            return socket
        peer = Peer(socket, session)
        peer.writer = asyncio.create_task(peer.write())
        self.peers.add(peer)
        try:
            peer.send({
                "type": "ready", "user": self.user,
                "cards": cards, "active_card": self.card_id, "bot_online": True,
                **({"can_recall": True} if self.conversation.retriever is not None else {}),
            })
            if self.typing:
                peer.send(self._typing_frame())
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
        finally:
            self.peers.discard(peer)
            peer.writer.cancel()
            with suppress(asyncio.CancelledError):
                await peer.writer
        return socket
