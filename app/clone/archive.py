import json
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from itertools import chain, groupby, islice
from pathlib import Path
from uuid import uuid4

from app.clone.config import OWNER_WITHOUT_QQ, CloneSettings, local_path
from app.clone.store import SentNotification
from app.core.archive import DailyArchive
from app.core.messages import Message
from app.inner.prompt import Turn
from app.llm.deepseek import ChatMessage

PROACTIVE_KINDS = {"reminder", "daily_summary"}
WEB_SENDER = "clone"


@dataclass(frozen=True)
class CloneRecord(Message):
    kind: str = "chat"
    turn_id: str | None = None
    tool_call_id: str | None = None


def notification_record(item: SentNotification, sender_id: str) -> CloneRecord:
    return CloneRecord(
        "clone", item.platform, "private", sender_id, item.message_id, item.body,
        item.sent_at, True, kind=item.kind,
    )


@dataclass(frozen=True)
class Dialogue:
    turn: Turn
    exchange: tuple[ChatMessage, ...]


class CloneArchive(DailyArchive):
    def __init__(self, settings: CloneSettings) -> None:
        super().__init__(
            settings.data_dir, settings.archive_timezone, bot="clone",
            check_file=lambda path: local_path(settings.data_dir, path.relative_to(settings.data_dir)),
        )
        self.owner_id = settings.owner_id
        self.senders = {"qq": settings.account_id, "web": WEB_SENDER, "cli": "clone"}

    @staticmethod
    def _decode(line: str | bytes) -> CloneRecord:
        record = json.loads(line)
        return CloneRecord(**record)

    def _private_messages(self, path: Path, platforms: tuple[str, ...]) -> Iterator[CloneRecord]:
        for message in super()._private_messages(path, platforms):
            if message.is_self:
                if message.sender_id == self.senders.get(message.platform):
                    yield message
            elif message.sender_id == self.owner_id or (
                message.platform == "web" and message.sender_id == OWNER_WITHOUT_QQ
            ):
                yield message

    def append_tool(
        self, message: ChatMessage, *, platform: str, sender_id: str, turn_id: str, ts: int, archive_ts: int,
    ) -> None:
        message = message.copy()
        message.pop("reasoning_content", None)
        calls = message.get("tool_calls")
        self.append(CloneRecord(
            "clone", platform, "private", sender_id, uuid4().hex,
            json.dumps(message, ensure_ascii=False) if calls else message["content"], ts, True,
            kind="tool_call" if calls else "tool_result", turn_id=turn_id,
            tool_call_id=message.get("tool_call_id"),
        ), archive_ts=archive_ts)

    def proactive_ids(self, candidates: set[str], *, platform: str = "qq") -> set[str]:
        found: set[str] = set()
        remaining = candidates.copy()
        if remaining:
            for message in self.recent_private_messages(platforms=(platform,)):
                if message.message_id in remaining and message.kind in PROACTIVE_KINDS:
                    remaining.remove(message.message_id)
                    found.add(message.message_id)
                    if not remaining:
                        break
        return found

    def recent_dialogue(self, limit: int) -> list[Dialogue]:
        records = (m for m in self.recent_private_messages(platforms=("qq", "web")) if m.kind not in PROACTIVE_KINDS)
        turns = (
            turn
            for _, group in groupby(records, key=lambda m: m.turn_id)
            for turn in _read_turns(group)
        )
        return list(reversed(list(islice(turns, limit))))


def _read_turns(records: Iterable[CloneRecord]) -> Iterator[Dialogue]:
    reply = None
    inbound = []
    tools = []
    for message in chain(records, (None,)):
        if reply is not None and message is not None and message.platform == reply.platform:
            if (not inbound and message.kind == "chat" and message.is_self and message.turn_id
                    and message.turn_id == reply.turn_id):
                reply = replace(reply, text=message.text + "\n" + reply.text)
                continue
            if message.kind == "chat" and not message.is_self:
                inbound.append(message.text)
                continue
            if message.is_self and message.kind in ("tool_call", "tool_result") and not inbound:
                tools.append(message)
                continue
        if inbound:
            yield Dialogue((
                {"role": "user", "content": "\n".join(reversed(inbound))},
                {"role": "assistant", "content": reply.text},
            ), _restore_exchange(reversed(tools)))
        inbound.clear()
        tools.clear()
        reply = message if message is not None and message.is_self and message.kind == "chat" else None


def _restore_exchange(records: Iterable[CloneRecord]) -> tuple[ChatMessage, ...]:
    result = []
    pending: set[str] = set()
    try:
        for record in records:
            if record.kind == "tool_call" and not pending:
                message = json.loads(record.text)
                pending = {call["id"] for call in message["tool_calls"]}
                if message["role"] != "assistant" or not pending:
                    return ()
                message.pop("reasoning_content", None)
                result.append(message)
            elif record.kind == "tool_result" and record.tool_call_id in pending:
                pending.remove(record.tool_call_id)
                result.append({"role": "tool", "tool_call_id": record.tool_call_id, "content": record.text})
            else:
                return ()
    except (ValueError, KeyError, TypeError):
        return ()
    return tuple(result) if not pending else ()
