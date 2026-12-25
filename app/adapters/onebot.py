import asyncio
import json
import logging
import re
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Sequence
from contextlib import nullcontext, suppress
from functools import partial
from time import time
from typing import Protocol, runtime_checkable
from uuid import uuid4

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, WebSocketException
from websockets.protocol import State

from app.alerts.service import AlertKind, AlertService
from app.config import DEFAULT_QQ_SYSTEM_TEXTS, DEFAULT_SEEN_LIMIT, CatchupSettings
from app.core.archive import DailyArchive
from app.core.messages import Message, is_authorized, is_qq_system_message

logger = logging.getLogger(__name__)
CQ_CODE = re.compile(r"\[CQ:[^\]]*\]")
FAKE_ONLINE_CODE = re.compile(r"(?<!\d)1006514(?!\d)")
HISTORY_RETRY_DELAYS = (2, 3, 4, 5)
HISTORY_ATTEMPT_TIMEOUT_SECONDS = 3
Delivery = Callable[[], Awaitable[None]]
SendPrivate = Callable[[str, str], Awaitable[str]]


def message_text(value: object) -> str:
    if isinstance(value, str):
        return (CQ_CODE.sub("", value).replace("&#91;", "[").replace("&#93;", "]")
                .replace("&amp;", "&"))
    if isinstance(value, list):
        parts = []
        for segment in value:
            if not isinstance(segment, dict) or segment.get("type") != "text":
                continue
            data = segment.get("data")
            if isinstance(data, dict) and isinstance(data.get("text"), str):
                parts.append(data["text"])
        return "".join(parts)
    return ""


class OneBotConversation(Protocol):
    owner_id: str
    archive: DailyArchive | None

    async def respond_batch(
        self, messages: Sequence[Message], *, deliver: Callable[[str], Awaitable[str]], reply_sender_id: str,
    ) -> str | None: ...


@runtime_checkable
class CardConversation(OneBotConversation, Protocol):
    card_id: str | None

    @property
    def uses_managed_card(self) -> bool: ...

    def refresh_card(self) -> None: ...

    async def respond_batch(
        self, messages: Sequence[Message], *, deliver: Callable[[str], Awaitable[str]], reply_sender_id: str,
        refresh_card: bool = True, recovered: bool = False,
        on_handled: Callable[[Sequence[Message]], None] | None = None,
    ) -> str | None: ...


def normalize(
    event: object, *, bot: str = "inner", include_groups: bool = False,
    include_nontext_self: bool = False, include_nontext: bool = False,
) -> Message | None:
    if not isinstance(event, dict):
        return None
    if event.get("post_type") not in ("message", "message_sent"):
        return None
    chat_type = event.get("message_type")
    if chat_type != "private" and not (include_groups and chat_type == "group"):
        return None
    sender_id = event.get("user_id")
    self_id = event.get("self_id")
    message_id = event.get("message_id")
    ts = event.get("time")
    if type(sender_id) not in (int, str) or type(message_id) not in (int, str) or type(ts) is not int:
        return None
    if not str(sender_id).strip() or not str(message_id).strip() or ts <= 0:
        return None
    if self_id is not None and (type(self_id) not in (int, str) or not str(self_id).isascii()):
        return None
    own = (
        bool(event.get("is_self"))
        or event["post_type"] == "message_sent"
        or str(sender_id) == str(self_id)
    )
    content = event.get("message", event.get("raw_message"))
    text = message_text(content)
    if not text.strip() and not (
        (include_nontext or (include_nontext_self and own)) and isinstance(content, (str, list))
    ):
        return None
    try:
        text.encode("utf-8")
        str(message_id).encode("utf-8")
    except UnicodeEncodeError:
        return None
    return Message(
        bot=bot,
        platform="qq",
        chat_type=chat_type,
        sender_id=str(sender_id),
        message_id=str(message_id),
        text=text,
        ts=ts,
        is_self=own,
    )


class ActionError(RuntimeError):
    pass


class DeliveryNotSent(ActionError):
    """The request did not send a message and can be retried."""


def _is_fake_online_error(response: dict) -> bool:
    code = response.get("retcode")
    if code == 1006514 or (isinstance(code, str) and code.strip() == "1006514"):
        return True
    return any(
        isinstance(value, str) and FAKE_ONLINE_CODE.search(value)
        for value in (response.get("message"), response.get("wording"))
    )


class OneBot:
    def __init__(
        self,
        url: str,
        conversation: OneBotConversation,
        *,
        token: str = "",
        reconnect_seconds: float = 2,
        action_timeout_seconds: float = 15,
        seen_limit: int = DEFAULT_SEEN_LIMIT,
        catchup: CatchupSettings = CatchupSettings(),
        bot: str = "inner",
        account_id: str | None = None,
        accept: Callable[[Message], bool] | None = None,
        system_private_texts: tuple[str, ...] = DEFAULT_QQ_SYSTEM_TEXTS,
        alerts: AlertService | None = None,
        proactive_ids: Callable[[set[str]], set[str]] | None = None,
    ) -> None:
        self.url = url
        self.conversation = conversation
        self.headers = {"Authorization": f"Bearer {token}"} if token else None
        self.reconnect_seconds = reconnect_seconds
        self.action_timeout_seconds = action_timeout_seconds
        self.seen_limit = max(1, seen_limit)
        self.seen: OrderedDict[str, None] = OrderedDict()
        self._catchup_pending: dict[str, int] = {}
        self.catchup = catchup
        self.bot = bot
        self.account_id = account_id
        self.proactive_ids = proactive_ids
        self._proactive_session: tuple[ClientConnection, SendPrivate, float] | None = None
        self.accept = accept if accept is not None else partial(
            is_authorized, owner_id=conversation.owner_id, bot=bot,
        )
        self.system_private_texts = system_private_texts
        self.alerts = alerts

    @property
    def connected_since(self) -> float | None:
        session = self._proactive_session
        return session[2] if session is not None and session[0].state is State.OPEN else None

    async def send_owner(self, text: str) -> str:
        session = self._proactive_session
        if session is None or session[0].state is not State.OPEN:
            raise DeliveryNotSent("OneBot 尚未连接并核验账号")
        return await session[1](self.conversation.owner_id, text)

    async def run(self) -> None:
        incoming: asyncio.Queue[Delivery] = asyncio.Queue()
        worker = asyncio.create_task(self._reply(incoming))
        alerts = self.alerts
        try:
            if alerts is not None:
                alerts.observe(AlertKind.WEBSOCKET_DOWN, failed=True)
            while True:
                try:
                    async with connect(self.url, additional_headers=self.headers, proxy=None) as socket:
                        if alerts is not None:
                            alerts.observe(AlertKind.WEBSOCKET_DOWN, failed=False)
                        logger.info("OneBot 已连接")
                        await self._session(socket, incoming)
                except (OSError, WebSocketException, TimeoutError) as exc:
                    logger.warning("OneBot 连接中断（%s）", type(exc).__name__)
                else:
                    logger.info("OneBot 已断开")
                if alerts is not None:
                    alerts.observe(AlertKind.WEBSOCKET_DOWN, failed=True)
                await asyncio.sleep(self.reconnect_seconds)
        finally:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker

    async def _session(self, socket: ClientConnection, incoming: asyncio.Queue[Delivery]) -> None:
        pending: dict[str, asyncio.Future[dict | None]] = {}
        caught_up_ids: set[str] = set()
        live_ids: set[str] | None = set() if self.catchup.enabled else None
        account_verified = self.account_id is None
        early_events: deque[dict] = deque(maxlen=self.seen_limit)
        alerts = self.alerts
        offline_notices = 0

        async def request_action(action: str, params: dict, *, proactive: bool = False) -> object:
            echo = uuid4().hex
            response = asyncio.get_running_loop().create_future()
            pending[echo] = response
            try:
                await socket.send(json.dumps({
                    "action": action,
                    "params": params,
                    "echo": echo,
                }, ensure_ascii=False))
                result = await asyncio.wait_for(response, self.action_timeout_seconds)
            except (ConnectionClosed, OSError, TimeoutError) as exc:
                if proactive:
                    raise ActionError(f"OneBot 未确认 {action} 的结果") from exc
                raise
            finally:
                pending.pop(echo, None)

            if result is None:
                raise ActionError(f"OneBot 在 {action} 返回前断开")
            retcode = result.get("retcode")
            failed = result.get("status") == "failed"
            if retcode not in (0, "0") or failed:
                if alerts is not None and action == "send_private_msg" and _is_fake_online_error(result):
                    alerts.observe(AlertKind.PRIVATE_SEND_FAILED, failed=True)
                if proactive and (
                    failed or type(retcode) is int
                    or (isinstance(retcode, str) and re.fullmatch(r"[+-]?0*[1-9][0-9]*", retcode.strip()))
                ):
                    raise DeliveryNotSent(f"OneBot 调用 {action} 失败")
                raise ActionError(f"OneBot 调用 {action} 失败")
            return result.get("data")

        async def send_private(recipient: str, text: str, *, proactive: bool = False) -> str:
            data = await request_action("send_private_msg", {
                "user_id": int(recipient),
                "message": [{"type": "text", "data": {"text": text}}],
            }, proactive=proactive)
            message_id = data.get("message_id") if isinstance(data, dict) else None
            if message_id is None:
                raise ActionError("OneBot 未确认私聊发送")
            if alerts is not None:
                alerts.observe(AlertKind.PRIVATE_SEND_FAILED, failed=False)
            reply_id = str(message_id)
            if live_ids is not None:
                live_ids.add(reply_id)
            return reply_id

        async def respond_live(message: Message, self_id: str) -> None:
            if message.message_id not in caught_up_ids:
                recovered = message.message_id in self._catchup_pending
                await self._respond(
                    [message], self_id, partial(send_private, message.sender_id),
                    recovered=recovered, handled_ids=caught_up_ids if recovered else live_ids,
                )

        async def get_history() -> list[object]:
            async with asyncio.timeout(HISTORY_ATTEMPT_TIMEOUT_SECONDS):
                data = await request_action("get_friend_msg_history", {
                    "user_id": self.conversation.owner_id,
                    "message_seq": "0",
                    "count": self.catchup.count,
                })
            messages = data.get("messages") if isinstance(data, dict) else None
            if not isinstance(messages, list):
                raise ActionError("OneBot 私聊历史格式无效")
            return messages

        async def deliver_history(entries: list[object]) -> None:
            nonlocal live_ids
            if live_ids is not None:
                handled_ids, live_ids = live_ids, None
                # A web switch must wait until the catch-up batch has used the selected card.
                switch_lock = getattr(self.conversation, "card_switch_lock", None)
                async with switch_lock if switch_lock is not None else nullcontext():
                    await self._catch_up(entries, socket, send_private, caught_up_ids, handled_ids)

        async def fetch_history() -> None:
            nonlocal live_ids
            for attempt, delay in enumerate((*HISTORY_RETRY_DELAYS, None), start=1):
                if socket.state is not State.OPEN:
                    break
                try:
                    entries = await get_history()
                except (ActionError, ConnectionClosed, OSError, TimeoutError) as exc:
                    if socket.state is not State.OPEN:
                        break
                    if delay is None:
                        logger.warning("私聊历史第 %d 次拉取失败（%s），放弃补回", attempt, type(exc).__name__)
                        break
                    logger.warning(
                        "私聊历史第 %d 次拉取失败（%s），%g 秒后重试", attempt, type(exc).__name__, delay,
                    )
                    await asyncio.sleep(delay)
                else:
                    if attempt > 1:
                        logger.info("私聊历史第 %d 次拉取成功", attempt)
                    if entries:
                        incoming.put_nowait(partial(deliver_history, entries))
                        return
                    break
            live_ids = None

        def receive_message(event: dict) -> None:
            if event.get("post_type") not in ("message", "message_sent"):
                return
            if self.account_id is not None and str(event.get("self_id")) != self.account_id:
                logger.info("忽略账号不匹配的 OneBot 消息（bot=%s）", self.bot)
                return
            if not account_verified:
                early_events.append(event)
                return
            message = normalize(
                event, bot=self.bot, include_groups=self.account_id is not None,
                include_nontext=self.account_id is not None,
            )
            if (
                message and not is_qq_system_message(message, self.system_private_texts)
                and self.accept(message)
            ):
                incoming.put_nowait(partial(respond_live, message, str(event.get("self_id") or self.bot)))

        async def prepare_session() -> None:
            nonlocal account_verified
            verified_since = time()
            if self.account_id is not None:
                try:
                    login = await request_action("get_login_info", {})
                    if not isinstance(login, dict) or str(login.get("user_id")) != self.account_id:
                        raise ActionError("登录账号与配置不一致")
                except (ActionError, ConnectionClosed, OSError, TimeoutError):
                    logger.warning("OneBot 登录账号核验失败（bot=%s）", self.bot)
                    await socket.close()
                    return
                account_verified = True
                verified_since = time()
                while early_events:
                    receive_message(early_events.popleft())
            if self.catchup.enabled:
                await fetch_history()
            if self.account_id is not None and socket.state is State.OPEN:
                self._proactive_session = (socket, partial(send_private, proactive=True), verified_since)

        async def poll_status(service: AlertService) -> None:
            while socket.state is State.OPEN:
                notices_at_request = offline_notices
                try:
                    status = await request_action("get_status", {})
                except (ActionError, ConnectionClosed, OSError) as exc:
                    logger.debug("OneBot 状态查询失败（%s）", type(exc).__name__)
                else:
                    online = status.get("online") if isinstance(status, dict) else None
                    if online is False or (online is True and offline_notices == notices_at_request):
                        service.observe(AlertKind.QQ_OFFLINE, failed=not online)
                await asyncio.sleep(service.status_poll_seconds)

        background = []
        if self.catchup.enabled or self.account_id is not None:
            background.append(asyncio.create_task(prepare_session()))
        if alerts is not None:
            background.append(asyncio.create_task(poll_status(alerts)))
        try:
            async for frame in socket:
                try:
                    event = json.loads(frame)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(event, dict):
                    continue

                echo = event.get("echo")
                if isinstance(echo, str) and echo in pending:
                    response = pending[echo]
                    if not response.done():
                        response.set_result(event)
                    continue

                if (
                    alerts is not None and event.get("post_type") == "notice"
                    and event.get("notice_type") == "bot_offline"
                ):
                    offline_notices += 1
                    alerts.observe(AlertKind.QQ_OFFLINE, failed=True)
                    continue
                receive_message(event)
        finally:
            self._proactive_session = None
            for task in background:
                task.cancel()
            live_ids = None
            for response in pending.values():
                if not response.done():
                    response.set_result(None)
            # A stop during cleanup belongs to run(), not to a cancelled child.
            await asyncio.gather(*background, return_exceptions=True)
            for task in background:
                if not task.cancelled():
                    task.result()

    async def _catch_up(
        self,
        entries: list[object],
        socket: ClientConnection,
        send_private: SendPrivate,
        caught_up_ids: set[str],
        live_ids: set[str],
    ) -> None:
        if socket.state is not State.OPEN:
            return
        now = int(time())
        earliest = max(0, now - self.catchup.max_age_minutes * 60)
        self._catchup_pending = {key: ts for key, ts in self._catchup_pending.items() if ts >= earliest}
        conversation = self.conversation
        owner = conversation.owner_id
        card_id = None
        if isinstance(conversation, CardConversation):
            conversation.refresh_card()
            if conversation.uses_managed_card:
                card_id = conversation.card_id
        self_messages: dict[str, int] = {}
        candidates: dict[str, tuple[Message, str]] = {}
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if self.account_id is not None:
                # History can omit self_id. The action already ran on the verified account.
                if "self_id" in entry and str(entry["self_id"]) != self.account_id:
                    continue
                entry = {"self_id": self.account_id, **entry}
            message = normalize(entry, bot=self.bot, include_nontext_self=True)
            if message is None or not earliest <= message.ts <= now:
                continue
            if is_qq_system_message(message, self.system_private_texts):
                continue
            if not message.is_self and self.accept(message):
                if message.message_id in live_ids:
                    caught_up_ids.add(message.message_id)
                elif message.message_id not in self.seen:
                    self_id = str(entry.get("self_id") or self.bot)
                    candidates.setdefault(message.message_id, (message, self_id))
            elif message.is_self and message.message_id not in live_ids:
                # A reply sent during the fetch must not hide earlier missed messages.
                self_messages[message.message_id] = max(self_messages.get(message.message_id, 0), message.ts)

        if not candidates:
            return
        if self.proactive_ids is not None:
            for message_id in self.proactive_ids(set(self_messages)):
                self_messages.pop(message_id, None)
        archive = conversation.archive
        archived = {}
        if card_id is None:
            latest_self = max(self_messages.values(), default=0)
        else:
            if archive is not None:
                archived = archive.private_message_cards(
                    candidates.keys() | self_messages.keys(), since=earliest, until=now,
                )
            latest_self = max((
                timestamp for message_id, timestamp in self_messages.items() if archived.get(message_id) == card_id
            ), default=0)
        # An archived inbound message already belongs to a card and must not be replayed under another.
        candidates = {
            key: value for key, value in candidates.items()
            if key not in archived and (key in self._catchup_pending or value[0].ts > latest_self)
        }
        if candidates and archive is not None and card_id is None:
            for message_id in archive.archived_message_ids(set(candidates), since=earliest, until=now):
                candidates.pop(message_id)
        if candidates:
            batch = sorted(candidates.values(), key=lambda item: item[0].ts)
            if isinstance(conversation, CardConversation):
                self._catchup_pending.update((key, message.ts) for key, (message, _) in candidates.items())
            await self._respond(
                [message for message, _ in batch], batch[-1][1], partial(send_private, owner), refresh_card=False,
                recovered=True, handled_ids=caught_up_ids,
            )

    async def _respond(
        self, messages: list[Message], self_id: str, deliver: Callable[[str], Awaitable[str]],
        *, refresh_card: bool = True, recovered: bool = False, handled_ids: set[str] | None = None,
    ) -> None:
        unseen = {}
        for message in messages:
            if message.message_id not in self.seen:
                unseen.setdefault(message.message_id, message)
            elif handled_ids is not None:
                handled_ids.add(message.message_id)
        if not unseen:
            return

        def mark_handled(turn: Sequence[Message]) -> None:
            for message in turn:
                key = message.message_id
                self._catchup_pending.pop(key, None)
                if handled_ids is not None:
                    handled_ids.add(key)
                self.seen[key] = None
                if len(self.seen) > self.seen_limit:
                    self.seen.popitem(last=False)

        batch = list(unseen.values())
        conversation = self.conversation
        if isinstance(conversation, CardConversation):
            await conversation.respond_batch(
                batch, deliver=deliver, reply_sender_id=self_id, refresh_card=refresh_card,
                recovered=recovered, on_handled=mark_handled,
            )
        else:
            mark_handled(batch)
            await conversation.respond_batch(batch, deliver=deliver, reply_sender_id=self_id)

    async def _reply(self, incoming: asyncio.Queue[Delivery]) -> None:
        while True:
            deliver = await incoming.get()
            try:
                await deliver()
            except (OSError, RuntimeError, ValueError, ConnectionClosed) as exc:
                logger.warning("私聊处理失败（%s）", type(exc).__name__)
