import asyncio
import json
import logging
import re
import sqlite3
import zlib
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import date, datetime, time as day_time
from pathlib import Path
from time import time
from zoneinfo import ZoneInfo

from app.alerts.service import AlertKind, AlertService
from app.config import DEFAULT_QQ_SYSTEM_TEXTS, ExtractionSettings, Settings, load_environment
from app.core.archive import DailyArchive, without_source_turns
from app.core.messages import Message, is_authorized, is_qq_system_message
from app.core.redact import redact_archive_text
from app.llm.deepseek import DeepSeek, InvalidModelOutput, LLM
from app.llm.embedding import Embedder, SiliconFlow
from app.memory.store import CHAR_MACRO, MEMORY_TYPES, Memory, MemoryStore
from app.persona.card import Card
from app.persona.registry import card_file, card_id_for_name, read_active_card_id

logger = logging.getLogger(__name__)
PROMPT_PATH = Path(__file__).with_name("extract_prompt.txt")
POLL_SECONDS = 15
RETRY_INITIAL_SECONDS = 60
RETRY_MAX_SECONDS = 60 * 60
RELATED_LIMIT = 10
USER_MACRO = "{{user}}"
EXTRACTION_ERRORS = (OSError, sqlite3.Error, ValueError, RuntimeError, TypeError, OverflowError)


class SourceExclusionsChanged(Exception):
    pass


@dataclass
class Window:
    messages: list[Message]
    offsets: dict[str, int]


def _day(timestamp: int, timezone: ZoneInfo) -> date:
    return datetime.fromtimestamp(timestamp, timezone).date()


def next_window(
    archive: DailyArchive, offsets: dict[str, int], owner_id: str, config: ExtractionSettings,
    now: int, *, force: bool = False, until: int | None = None,
    before_id: str | None = None, through_id: str | None = None,
    system_private_texts: tuple[str, ...] = DEFAULT_QQ_SYSTEM_TEXTS,
) -> Window | None:
    updated = offsets.copy()
    messages: list[Message] = []
    turns = 0
    awaiting_replies: set[tuple[str, str | None]] = set()
    idle_seconds = config.idle_minutes * 60
    for name, offset, message in archive.pending_records(offsets):
        if message is not None and (
            (until is not None and message.ts >= until) or message.message_id == before_id
        ):
            break
        if message is None:
            updated[name] = offset
            continue
        conversation = message.platform, message.card_id
        if (
            message.bot != "inner" or message.chat_type != "private" or message.command is not None
            or is_qq_system_message(message, system_private_texts)
            or (not message.is_self and not is_authorized(message, owner_id))
            or (message.is_self and conversation not in awaiting_replies)
        ):
            updated[name] = offset
            continue
        if messages:
            previous = messages[-1]
            if (
                _day(previous.ts, archive.timezone) != _day(message.ts, archive.timezone)
                or abs(message.ts - previous.ts) >= idle_seconds
            ):
                return Window(messages, updated)
        messages.append(message)
        updated[name] = offset
        if message.message_id == through_id:
            return Window(messages, updated)
        if message.is_self:
            awaiting_replies.remove(conversation)
            turns += 1
            if turns >= config.turns:
                return Window(messages, updated)
        else:
            awaiting_replies.add(conversation)

    if messages:
        latest = max(message.ts for message in messages)
        if not (force or now - latest >= idle_seconds or _day(latest, archive.timezone) < _day(now, archive.timezone)):
            return None
    return Window(messages, updated) if updated != offsets else None


def memory_text_normalizer(card_names: Iterable[str], user_name: str) -> Callable[[str], str]:
    aliases = [(user_name, USER_MACRO), *((name, CHAR_MACRO) for name in card_names)]
    names = {
        name.strip(): macro for name, macro in aliases
        if isinstance(name, str) and len(name.strip()) >= 2
    }
    if not names:
        return redact_archive_text
    alternatives = "|".join(re.escape(name) for name in sorted(names, key=len, reverse=True))
    pattern = re.compile(r"\{\{(?:char|user)\}\}|\[[^\[\]\n]+已打码\]|" rf"(?P<name>{alternatives})")

    def normalize(text: str) -> str:
        redacted = redact_archive_text(text)
        return pattern.sub(lambda match: names.get(match["name"], match[0]), redacted)

    return normalize


def _parse_memory(
    row: object, sources: dict[str, Message], related: set[int], timezone: ZoneInfo, user_name: str,
    card_id: str,
) -> Memory:
    if not isinstance(row, dict):
        raise ValueError("条目不是对象")
    text, kind, scene = row.get("text"), row.get("type"), row.get("scene")
    if not isinstance(text, str) or not text.strip() or kind not in MEMORY_TYPES:
        raise ValueError("text 或 type 无效")
    if "scene" not in row:
        raise ValueError("缺少 scene")
    if kind == "quote" and (not isinstance(scene, str) or not scene.strip()):
        raise ValueError("原话片段缺少场景")
    if kind != "quote" and scene is not None:
        raise ValueError("非原话片段的 scene 必须为空")
    importance, confidence = row.get("importance"), row.get("confidence")
    if not all(type(value) in (int, float) and 0 <= value <= 1 for value in (importance, confidence)):
        raise ValueError("importance 或 confidence 无效")
    private = row.get("private_to_card", False)
    if type(private) is not bool:
        raise ValueError("private_to_card 必须是布尔值")
    source_ids, linked_ids = row.get("source_msg_ids"), row.get("linked_ids")
    if not isinstance(source_ids, list) or not source_ids or not all(
        isinstance(item, str) and item in sources for item in source_ids
    ):
        raise ValueError(f"source_msg_ids 缺失或包含非 {user_name} 消息")
    if not isinstance(linked_ids, list):
        linked_ids = []
    linked_ids = [item for item in linked_ids if type(item) is int and item in related]
    date_text = row.get("valid_from")
    try:
        day = date.fromisoformat(date_text)
        if day.isoformat() != date_text:
            raise ValueError
        timestamp = int(datetime.combine(day, day_time.min, timezone).timestamp())
    except (TypeError, ValueError, OverflowError, OSError):
        raise ValueError("valid_from 必须是 YYYY-MM-DD 日期") from None
    try:
        text.encode("utf-8")
        if scene is not None:
            scene.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("text 或 scene 包含无效字符") from None
    normalize = memory_text_normalizer((sources[item].card_name or "" for item in source_ids), user_name)
    text = normalize(text.strip())
    scene = normalize(scene.strip()) if scene is not None else None
    if kind == "quote":
        # A substring may omit a preceding negation or a correction in the next sentence.
        if len(set(source_ids)) != 1 or normalize(sources[source_ids[0]].text.strip()) != text:
            raise ValueError("原话与完整来源消息不符")
        private = private or CHAR_MACRO in scene
    return Memory(
        text, kind, timestamp,
        source_at=max(sources[item].ts for item in source_ids),
        source_msg_ids=tuple(dict.fromkeys(source_ids)), linked_ids=tuple(dict.fromkeys(linked_ids)),
        scene=scene,
        importance=importance, confidence=confidence,
        scope_card_id=card_id if CHAR_MACRO in text or kind == "relationship" or private else None,
    )


class Extractor:
    def __init__(
        self, archive: DailyArchive, store: MemoryStore, owner_id: str,
        config: ExtractionSettings, llm: LLM, embedder: Embedder, *, card_name: str = "", user_name: str = "",
        system_private_texts: tuple[str, ...] = DEFAULT_QQ_SYSTEM_TEXTS,
        resolve_card_name: Callable[[str], str] | None = None,
    ) -> None:
        self.archive = archive
        self.store = store
        self.owner_id = owner_id
        self.config = config
        self.llm = llm
        self.embedder = embedder
        self.system_private_texts = system_private_texts
        self.prompt = PROMPT_PATH.read_text(encoding="utf-8")
        self._legacy_card_name = card_name
        self._legacy_card_id = card_id_for_name(card_name)
        self._user_name = user_name
        self._resolve_card_name = resolve_card_name
        self._lock = asyncio.Lock()

    async def _memories(
        self, messages: list[Message], card_id: str, *, skip: str | None = None,
    ) -> list[tuple[Memory, list[float]]]:
        sources = {}
        occurrences = Counter(message.message_id for message in messages)
        card_names: dict[str, str] = {}
        for message in messages:
            if message.is_self or not message.message_id or occurrences[message.message_id] != 1:
                continue
            name = message.card_name
            if name is None and message.card_id is not None and self._resolve_card_name is not None:
                if message.card_id not in card_names:
                    card_names[message.card_id] = self._resolve_card_name(message.card_id)
                name = card_names[message.card_id]
            name = name or (self._legacy_card_name if message.card_id is None else "")
            sources[message.message_id] = replace(message, card_name=name)
        if not sources:
            return []
        material = [
            {
                "speaker": CHAR_MACRO if message.is_self else USER_MACRO,
                "date": _day(message.ts, self.archive.timezone).isoformat(),
                "message_id": message.message_id,
                "text": redact_archive_text(message.text),
            }
            for message in messages
        ]
        window_text = "\n".join(f"{item['speaker']}: {item['text']}" for item in material)
        vector = await self.embedder.embed(window_text)
        matches = await asyncio.to_thread(
            self.store.search, vector, limit=RELATED_LIMIT, min_confidence=self.config.min_confidence, card_id=card_id,
        )
        related = [
            {"id": memory.id, "text": redact_archive_text(memory.text), "type": memory.type}
            for memory, _ in matches
        ]
        prompt = self.prompt
        payload = {"messages": material, "related_memories": related}
        if skip:
            prompt += "\n跳过 skip 指定的事及其细节，只抽其他事，不得引用整条原话。"
            payload["skip"] = skip
        rows = await self._extract_rows(prompt, payload)
        related_ids = {item["id"] for item in related}
        pending = []
        for index, row in enumerate(rows, start=1):
            try:
                memory = _parse_memory(row, sources, related_ids, self.archive.timezone, self._user_name, card_id)
            except ValueError as exc:
                logger.warning("跳过不合格记忆条目 #%d（%s）", index, exc)
                continue
            if skip and memory.type == "quote":
                continue
            pending.append((memory, await self.embedder.embed(memory.text)))
        return pending

    async def _extract_rows(self, prompt: str, payload: dict) -> list:
        raw = await self.llm.complete([
            {"role": "system", "content": prompt},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
        ], json_mode=True)
        try:
            result = json.loads(raw)
        except (ValueError, RecursionError):
            raise InvalidModelOutput("抽取回复不是有效 JSON") from None
        if not isinstance(result, dict) or not isinstance(result.get("memories"), list):
            raise InvalidModelOutput("抽取回复缺少 memories 数组")
        return result["memories"]

    def _commit(
        self, offsets: dict[str, int], window: Window, memories: list[tuple[Memory, list[float]]], excluded: set[str],
    ) -> bool:
        try:
            with self.store.extraction_transaction(offsets, window.offsets) as db:
                if self.store.suppressed_source_ids(db=db) != excluded:
                    raise SourceExclusionsChanged
                for memory, vector in memories:
                    self.store.insert(memory, vector, db=db)
        except SourceExclusionsChanged:
            return False
        return True

    async def run_pending(
        self, *, force: bool = False, now: int | None = None, until: int | None = None,
        before_id: str | None = None, through_id: str | None = None,
    ) -> int:
        inserted = 0
        while True:
            async with self._lock:
                offsets = await asyncio.to_thread(self.store.extraction_offsets)
                window = await asyncio.to_thread(
                    next_window, self.archive, offsets, self.owner_id, self.config,
                    int(time()) if now is None else now, force=force, until=until, before_id=before_id,
                    through_id=through_id, system_private_texts=self.system_private_texts,
                )
                if window is None:
                    return inserted
                excluded = await asyncio.to_thread(self.store.suppressed_source_ids)
                # Keep one archive checkpoint while giving each model call a single conversation.
                conversations: dict[tuple[str, str], list[Message]] = defaultdict(list)
                for message in without_source_turns(window.messages, excluded):
                    conversations[message.platform, message.card_id or self._legacy_card_id].append(message)
                memories = []
                for (_, card_id), messages in conversations.items():
                    memories.extend(await self._memories(messages, card_id))
                if await asyncio.to_thread(self._commit, offsets, window, memories, excluded):
                    inserted += len(memories)
                    if through_id and window.messages and window.messages[-1].message_id == through_id:
                        return inserted

    async def run(self, *, alerts: AlertService | None = None) -> None:
        retry_seconds = 0
        while True:
            try:
                inserted = await self.run_pending()
            except EXTRACTION_ERRORS as exc:
                if alerts is not None:
                    alerts.observe(AlertKind.EXTRACTION_FAILED, failed=True)
                retry_seconds = min(RETRY_MAX_SECONDS, retry_seconds * 2 or RETRY_INITIAL_SECONDS)
                logger.warning(
                    "批量抽取失败，未完成的窗口将在 %d 秒后重试（%s）",
                    retry_seconds, type(exc).__name__,
                )
            else:
                if alerts is not None:
                    alerts.observe(AlertKind.EXTRACTION_FAILED, failed=False)
                retry_seconds = 0
                if inserted:
                    logger.info("批量抽取写入 %d 条记忆", inserted)
            await asyncio.sleep(retry_seconds or POLL_SECONDS)


def create_extractor(settings: Settings, *, fake: bool = False, card: Card | None = None) -> Extractor:
    if fake:
        raise ValueError("使用假 LLM")
    if load_environment(settings.data_dir, "PA_LIVE_LLM")["PA_LIVE_LLM"] != "1":
        raise ValueError("需要 PA_LIVE_LLM=1")
    keys = load_environment(settings.data_dir, "DEEPSEEK_INNER_API_KEY", "SILICONFLOW_API_KEY")
    for name, key in keys.items():
        if not key:
            raise ValueError(f"缺少 {name}")
    store = MemoryStore(settings.data_dir, settings.embedding, initialize=False)
    active_card_id = read_active_card_id(settings.data_dir)
    if card is None:
        try:
            card = Card.load(settings.data_dir / card_file(active_card_id) if active_card_id else settings.card)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, RecursionError, zlib.error):
            logger.warning("批量抽取无法读取角色卡名称，将继续使用代称提示词")
    llm = DeepSeek(
        settings.base_url, settings.extraction.model or settings.judge_model,
        settings.llm_timeout_seconds, keys["DEEPSEEK_INNER_API_KEY"],
    )
    embedding = settings.embedding
    embedder = SiliconFlow(
        embedding.base_url, embedding.model, embedding.dimensions, embedding.timeout_seconds,
        keys["SILICONFLOW_API_KEY"],
    )

    def resolve_card_name(card_id: str) -> str:
        try:
            return Card.load(settings.data_dir / card_file(card_id)).text("name")
        except (OSError, ValueError, TypeError, RecursionError, zlib.error):
            logger.warning("批量抽取无法读取归档所属的角色卡名称，将继续使用代称提示词")
            return ""

    return Extractor(
        DailyArchive(settings.data_dir, settings.archive_timezone, legacy_card_id=active_card_id),
        store, settings.owner_id, settings.extraction, llm, embedder,
        card_name=card.text("name") if card else "", user_name=settings.user_name,
        system_private_texts=settings.qq_system_texts, resolve_card_name=resolve_card_name,
    )
