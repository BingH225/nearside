import json
import logging
from collections.abc import Callable, Iterable, Iterator
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from itertools import chain
from pathlib import Path
from zoneinfo import ZoneInfo

from app.core.messages import Message, is_authorized
from app.core.redact import redact_archive_text
from app.persona.registry import read_archive_default

logger = logging.getLogger(__name__)
PRIVATE_CHAT_PLATFORMS = ("qq", "web")


def _reverse_lines(path: Path) -> Iterator[bytes]:
    with path.open("rb") as file:
        position = file.seek(0, 2)
        partial = b""
        while position:
            size = min(position, 64 * 1024)
            position -= size
            file.seek(position)
            partial, *lines = (file.read(size) + partial).split(b"\n")
            yield from reversed(lines)
        if partial:
            yield partial


class DailyArchive:
    def __init__(
        self, data_dir: Path, timezone: ZoneInfo, *, bot: str = "inner",
        reply_sender_id: str | None = None, check_file: Callable[[Path], Path] | None = None,
        legacy_card_id: str | None = None,
    ) -> None:
        self.directory = data_dir / "archive" / "raw"
        self.timezone = timezone
        self.bot = bot
        self.reply_sender_id = reply_sender_id
        self.check_file = check_file
        self._legacy_card_id = self._legacy_card_name = None
        if bot == "inner":
            # A fixed default preserves both card ownership and the saved JSONL byte offsets.
            archive_card_id, self._legacy_card_name = read_archive_default(data_dir)
            self._legacy_card_id = archive_card_id or legacy_card_id

    def _file(self, name: str) -> Path:
        path = self.directory / name
        return self.check_file(path) if self.check_file else path

    @staticmethod
    def _decode(line: str | bytes) -> Message:
        return Message(**json.loads(line))

    def _message(self, line: bytes) -> Message:
        message = self._decode(line)
        if (
            type(message.ts) is not int or type(message.is_self) is not bool
            or not all(isinstance(value, str) for value in (
                message.bot, message.platform, message.chat_type, message.sender_id,
                message.message_id, message.text,
            ))
            or any(value is not None and not isinstance(value, str) for value in (message.card_id, message.card_name))
            or message.command not in (None, "receipt", "dialogue")
            or message.reply_to is not None and (
                not message.is_self or not isinstance(message.reply_to, list)
                or not all(isinstance(value, str) for value in message.reply_to)
            )
        ):
            raise ValueError("原始归档包含格式无效的消息")
        if self.bot == message.bot == "inner" and message.card_id is None:
            return replace(message, card_id=self._legacy_card_id, card_name=message.card_name or self._legacy_card_name)
        return message

    def append(self, message: Message, *, archive_ts: int | None = None) -> None:
        day = datetime.fromtimestamp(message.ts if archive_ts is None else archive_ts, self.timezone).date()
        message = replace(message, text=redact_archive_text(message.text))
        path = self._file(f"{day}.jsonl")
        self.directory.mkdir(parents=True, exist_ok=True)
        record = asdict(message)
        if message.command is None:
            del record["command"]
        if message.reply_to is None:
            del record["reply_to"]
        with path.open("a", encoding="utf-8") as file:
            file.write(json.dumps(record, ensure_ascii=False) + "\n")

    def pending_records(
        self, offsets: dict[str, int], *, paths: Iterable[Path] | None = None,
    ) -> Iterator[tuple[str, int, Message | None]]:
        """Yield complete records with their end offsets, using None for a bad record."""
        for path in paths if paths is not None else sorted(self.directory.glob("????-??-??.jsonl")):
            try:
                file = self._file(path.name).open("rb")
            except FileNotFoundError:
                if paths is None:
                    raise
                continue
            with file:
                end = file.seek(0, 2)
                offset = offsets.get(path.name, 0)
                if end < offset:
                    raise ValueError("原始归档短于已保存的抽取进度")
                file.seek(offset)
                while file.tell() < end:
                    start = file.tell()
                    line = file.readline(end - start)
                    if not line.endswith(b"\n"):
                        break
                    try:
                        message = self._message(line)
                    except (ValueError, TypeError, RecursionError):
                        logger.warning("跳过原始归档坏行（%s，字节偏移 %d）", path.name, start)
                        message = None
                    yield path.name, file.tell(), message

    def private_messages(self, since: int, until: int) -> Iterator[Message]:
        paths = reversed(list(self._date_paths(since, until - 1)))
        for _, _, message in self.pending_records({}, paths=paths):
            if (
                message is not None and since <= message.ts < until
                and message.bot == self.bot and message.chat_type == "private"
                and (not message.is_self or self.reply_sender_id in (None, message.sender_id))
            ):
                yield message

    def recent_turns(self, owner_id: str, limit: int, *, card_id: str | None = None) -> list[tuple[Message, Message]]:
        return [
            (replace(inbound[0], text="\n".join(item.text for item in inbound)), reply)
            for inbound, reply in self.recent_turn_messages(owner_id, limit, card_id=card_id)
        ]

    def recent_turn_messages(
        self, owner_id: str, limit: int, *, card_id: str | None = None,
        excluded_source_ids: set[str] | None = None, include_cli: bool = False,
    ) -> list[tuple[list[Message], Message]]:
        if limit <= 0:
            return []

        turns = []
        reply = None
        inbound = []
        platforms = PRIVATE_CHAT_PLATFORMS if self.bot == "inner" else ("qq",)
        if include_cli:
            platforms = (*platforms, "cli")
        # Walk backward from each reply through the preceding run of owner messages.
        # Older web replies without source IDs only had one inbound message.
        for message in chain(self.recent_private_messages(platforms=platforms), (None,)):
            if (
                reply is not None and message is not None and message.platform == reply.platform
                and message.card_id == reply.card_id and message.command == reply.command
                and is_authorized(message, owner_id, bot=self.bot)
                and (reply.reply_to is None or message.message_id in reply.reply_to)
                and (message.platform == "qq" or reply.reply_to is not None or not inbound)
            ):
                inbound.append(message)
                continue
            if (reply is not None and not inbound and message is not None and message.is_self
                    and reply.platform == message.platform == "web" and reply.card_id == message.card_id
                    and reply.reply_to and message.reply_to == reply.reply_to):
                reply = replace(reply, text=message.text + "\n" + reply.text)
                continue
            if inbound:
                if not excluded_source_ids or excluded_source_ids.isdisjoint(item.message_id for item in inbound):
                    turns.append((list(reversed(inbound)), reply))
                    if len(turns) == limit:
                        break
                inbound.clear()
            reply = message if (
                message is not None and message.is_self and message.command != "receipt"
                and (not excluded_source_ids or excluded_source_ids.isdisjoint(message.reply_to or ()))
                and (card_id is None or message.card_id == card_id)
            ) else None
        turns.reverse()
        return turns

    def archived_message_ids(self, message_ids: set[str], *, since: int, until: int) -> set[str]:
        return set(self.private_message_cards(message_ids, since=since, until=until))

    def private_message_cards(self, message_ids: set[str], *, since: int, until: int) -> dict[str, str | None]:
        found: dict[str, str | None] = {}
        if message_ids:
            for message in self.recent_private_messages(self._date_paths(since, until)):
                if since <= message.ts <= until and message.message_id in message_ids:
                    found.setdefault(message.message_id, message.card_id)
                    if len(found) == len(message_ids):
                        break
        return found

    def _date_paths(self, since: int, until: int) -> Iterator[Path]:
        first = datetime.fromtimestamp(since, self.timezone).date()
        day = datetime.fromtimestamp(until, self.timezone).date()
        while day >= first:
            yield self.directory / f"{day}.jsonl"
            day -= timedelta(days=1)

    def source_timestamps(self, message_ids: set[str], owner_id: str) -> set[int]:
        timestamps = set()
        remaining = set(message_ids)
        if remaining:
            for message in self.recent_private_messages(platforms=(*PRIVATE_CHAT_PLATFORMS, "cli")):
                if message.message_id in remaining and is_authorized(message, owner_id, bot=self.bot):
                    remaining.remove(message.message_id)
                    timestamps.add(message.ts)
                    if not remaining:
                        break
        return timestamps

    def recent_private_messages(
        self, paths: Iterable[Path] | None = None, *,
        platforms: tuple[str, ...] = ("qq",), chronological: bool = False,
    ) -> Iterator[Message]:
        if paths is None:
            try:
                paths = sorted(self.directory.glob("????-??-??.jsonl"), reverse=True)
            except OSError:
                return
        for path in paths:
            messages = self._private_messages(path, platforms)
            # Catch-up can append older QQ messages after newer records on the same day.
            yield from sorted(messages, key=lambda message: message.ts, reverse=True) if chronological else messages

    def _private_messages(self, path: Path, platforms: tuple[str, ...]) -> Iterator[Message]:
        try:
            for line in _reverse_lines(self._file(path.name)):
                try:
                    message = self._message(line)
                except (ValueError, TypeError, RecursionError):
                    continue
                if (
                    message.bot == self.bot and message.platform in platforms
                    and message.chat_type == "private"
                    and (not message.is_self or self.reply_sender_id in (None, message.sender_id))
                ):
                    yield message
        except OSError:
            return


def without_source_turns(messages: list[Message], source_ids: set[str]) -> list[Message]:
    """Omit turns containing an excluded source, including their associated replies."""
    if not source_ids:
        return messages
    omitted = set()
    inbound: dict[tuple[str, str | None], list[int]] = {}
    for index, message in enumerate(messages):
        key = message.platform, message.card_id
        if message.is_self:
            batch = inbound.pop(key, ())
            if message.reply_to is not None:
                batch = [i for i in batch if messages[i].message_id in message.reply_to]
            if not source_ids.isdisjoint(message.reply_to or ()) or any(
                messages[i].message_id in source_ids for i in batch
            ):
                omitted.update(batch)
                omitted.add(index)
        else:
            inbound.setdefault(key, []).append(index)
            if message.message_id in source_ids:
                omitted.add(index)
    return [message for index, message in enumerate(messages) if index not in omitted]
