import asyncio
import logging
import unicodedata
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from datetime import date, datetime, time as day_time
from functools import partial
from pathlib import Path
from time import time
from uuid import uuid4

from app.config import Settings
from app.core.archive import DailyArchive
from app.core.dates import DAY, mentioned_dates
from app.core.live_dialogue import LiveDialogue
from app.core.messages import Message, is_authorized
from app.core.redact import redact_archive_text
from app.inner.commands import ChatCommands, Command
from app.inner.memory_turn import RULE, ChatMemory, collect_results, result_prompt
from app.inner.prompt import PromptBuilder, TimedTurn
from app.llm.deepseek import LLM, create_llm
from app.llm.embedding import Embedder, FakeEmbedder
from app.memory.data_repository import prepare_card_repository, switch_card
from app.memory.decay import DAY_SECONDS
from app.memory.keywords import matching_turns
from app.memory.retrieve import MemoryRetriever, create_retriever
from app.memory.store import Memory
from app.persona.card import Card
from app.persona.lorebook import Lorebook
from app.persona.preset import Preset
from app.persona.registry import card_file, card_id_for_name, card_read_lock, read_active_card_id
from app.reflection.files import card_memory_dir, dated_diaries, read_text, read_thoughts

logger = logging.getLogger(__name__)
TurnFollowups = Callable[[], Sequence[Message]]


class CardChangedError(RuntimeError):
    pass


def _turn(text: str, reply: Message, user_ts: int) -> TimedTurn:
    messages = {"role": "user", "content": text}, {"role": "assistant", "content": reply.text}
    return TimedTurn(messages, user_ts, reply.ts)


def _card_version(path: Path) -> tuple[int, int]:
    info = path.stat()
    return info.st_ino, info.st_mtime_ns


class Conversation:
    def __init__(
        self, settings: Settings, prompt: PromptBuilder, llm: LLM, *,
        archive: DailyArchive | None, restore_history: bool = True, retriever: MemoryRetriever | None = None,
        card_id: str | None = None, follow_active: bool = False, card_version: tuple[int, int] | None = None,
        judge: LLM | None = None, command_embedder: Embedder | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._settings = settings
        self.owner_id = settings.owner_id
        self.prompt = prompt
        self.llm = llm
        self.judge = judge
        self.memory: ChatMemory | None = None
        self.archive = archive
        self.clock = clock if clock is not None else lambda: time()
        self.retriever = retriever
        self.on_archived: Callable[[Message], None] | None = None
        self.on_typing: Callable[[bool], None] | None = None
        self.on_card_changed: Callable[[str], None] | None = None
        self.card_id = card_id
        self.last_reply_is_receipt = False
        self._commands = ChatCommands(settings, archive, retriever, judge, command_embedder)
        self._follow_active = follow_active
        self._card_version = card_version
        self._restore_history = restore_history
        self._responding = False
        self._history: deque[tuple[set[str], TimedTurn]] = deque(maxlen=settings.history_turns)
        self._session_histories: dict[str | None, deque[tuple[set[str], TimedTurn]]] = {}
        self._load_history()
        self._lock = asyncio.Lock()
        self.card_switch_lock = asyncio.Lock()

    @property
    def uses_managed_card(self) -> bool:
        return self._card_version is not None

    def _load_history(self) -> None:
        self._history.clear()
        if self.archive is not None and self._restore_history:
            try:
                # Keep reversible turns in the cache. _prompt_history checks their current status on each read.
                excluded = self.retriever.store.suppressed_source_ids(include_paused=False) if self.retriever else set()
            except Exception as exc:
                logger.warning("归档出处排除项读取失败（%s）", type(exc).__name__)
                return
            self._history.extend(
                ({item.message_id for item in inbound}, _turn("\n".join(item.text for item in inbound), reply, inbound[0].ts))
                for inbound, reply in self.archive.recent_turn_messages(
                    self.owner_id, self._settings.history_turns, card_id=self.card_id, excluded_source_ids=excluded,
                )
            )

    async def _prompt_history(self) -> list[TimedTurn]:
        try:
            excluded = await asyncio.to_thread(self.retriever.store.suppressed_source_ids) if self.retriever else set()
        except Exception as exc:
            logger.warning("归档出处排除项读取失败（%s）", type(exc).__name__)
            return []
        return [turn for sources, turn in self._history if sources.isdisjoint(excluded)]

    def refresh_card(self) -> None:
        if not self._follow_active or self._responding:
            return
        data_dir = self._settings.data_dir
        with card_read_lock(data_dir):
            card_id = read_active_card_id(data_dir)
            if card_id is None:
                return
            path = data_dir / card_file(card_id)
            version = _card_version(path)
            if card_id == self.card_id and version == self._card_version:
                return
            prompt = load_prompt(self._settings, path)
        previous_card = self.card_id
        self.prompt, self.card_id, self._card_version = prompt, card_id, version
        if card_id == previous_card:
            return
        self._commands.pending.clear()
        if self._restore_history:
            self._load_history()
        else:
            self._session_histories[previous_card] = self._history
            self._history = self._session_histories.pop(card_id, deque(maxlen=self._settings.history_turns))
        if self.on_card_changed is not None:
            self.on_card_changed(card_id)

    async def switch_card(self, card_id: str) -> bool:
        async with self.card_switch_lock, self._lock:
            if not self.uses_managed_card:
                raise ValueError("当前角色卡由启动参数或单卡配置指定")
            previous = self.card_id
            await asyncio.to_thread(switch_card, self._settings.data_dir, card_id)
            self.refresh_card()
            return self.card_id != previous

    async def respond(
        self,
        message: Message,
        *,
        deliver: Callable[[str], Awaitable[str]] | None = None,
        reply_sender_id: str = "inner",
        expected_card_id: str | None = None,
    ) -> str | None:
        return await self.respond_batch(
            (message,), deliver=deliver, reply_sender_id=reply_sender_id, expected_card_id=expected_card_id,
        )

    def is_immediate(self, message: Message, *, card_id: str | None) -> bool:
        return self._commands.is_immediate(message, card_id=card_id)

    def _card_background(
        self, dates: list[date], blocked_days: set[str] | None, paused_days: set[str],
    ) -> tuple[str, str, list[str], list[tuple[str, str]]]:
        if self.card_id is None:
            return "", "", [], []
        data_dir = self._settings.data_dir
        directory = card_memory_dir(data_dir, self.card_id)
        include_bond_and_thoughts = blocked_days is not None and not blocked_days

        def safe_read(read, fallback, *args, **kwargs):
            try:
                return read(*args, **kwargs) or fallback
            except (OSError, ValueError, RecursionError) as exc:
                logger.warning("角色卡背景资料读取失败（%s，%s）", self.card_id, type(exc).__name__)
                return fallback

        with card_read_lock(data_dir):
            return (
                safe_read(read_text, "", directory / "self.md"),
                safe_read(read_text, "", directory / "bond.md") if include_bond_and_thoughts else "",
                safe_read(read_thoughts, [], directory / "thoughts.json") if include_bond_and_thoughts else [],
                safe_read(dated_diaries, [], directory, dates, blocked_days=(blocked_days or set()) | paused_days),
            )

    def _dated_memories(self, dates: list[date]) -> list[Memory]:
        store = self.retriever.store
        zone = self._settings.archive_timezone
        return [
            memory for day in dates if day < date.max for memory in store.dormant_between(
                int(datetime.combine(day, day_time.min, zone).timestamp()),
                int(datetime.combine(day + DAY, day_time.min, zone).timestamp()),
                limit=self._settings.retrieval.max_total_chars // 4, card_id=self.card_id,
            )
        ]

    async def _retrieval_query(self, text: str) -> str:
        config = self._settings.retrieval.context_query
        recall = config.enabled and any(signal in text for signal in config.signals)
        history = []
        if recall or (
            config.enabled and self._history and sum(
                not char.isspace() and not unicodedata.category(char).startswith("P") for char in text
            ) < config.short_chars
        ):
            history = await self._prompt_history()
            if not recall and history and self.clock() - history[-1].reply_ts > self._settings.time_awareness.gap_minutes * 60:
                history = []
        current = text[-config.max_query_chars:] if recall or history else text
        parts = [current]
        remaining = config.max_query_chars - len(current)
        turns = ["\n".join(message["content"] for message in turn.messages)
                 for turn in history[-config.context_turns:]] if remaining > 1 else []
        if recall and len(turns) > 1:
            candidates = [turn[-(remaining - 1):] for turn in turns]
            turns = await asyncio.to_thread(matching_turns, current, candidates, config.signals)
        for turn in reversed(turns):
            if remaining <= 1:
                break
            context = turn[-(remaining - 1):]
            parts.append(context)
            remaining -= len(context) + 1
        query = "\n".join(reversed(parts))
        logger.debug("记忆检索查询改写=%s 使用轮数=%d", query != text, len(parts) - 1)
        return query

    async def _prompt_background(
        self, messages: Sequence[Message], text: str, *, important: bool = False,
    ) -> tuple[dict, list[tuple[int, str]]]:
        config = self._settings.reflection
        dates = list(dict.fromkeys(
            day for message in messages
            for day in mentioned_dates(message.text, datetime.fromtimestamp(message.ts, config.zone).date())
        )) if not important else []
        blocked_days = set()
        paused_days = set()
        if self.retriever:
            try:
                blocked_days = await asyncio.to_thread(self.retriever.store.pending_cleanup_days)
                paused_days = await asyncio.to_thread(self.retriever.store.paused_days, self.card_id)
            except Exception as exc:
                logger.warning("待清理日期读取失败（%s）", type(exc).__name__)
                blocked_days, dates = None, []
        self_text, bond, thoughts, diary = "", "", [], []
        if self.card_id is not None:
            self_text, bond, thoughts, diary = await asyncio.to_thread(
                self._card_background, dates, blocked_days, paused_days,
            )
        memories, dormant, conflicts = [], [], []
        total_budget = min(self._settings.retrieval.max_total_chars, 6000) if important else None
        if self.retriever:
            try:
                if important:
                    now = int(time())
                    await asyncio.to_thread(self.retriever.store.decay_active, now, self._settings.retrieval)
                    memories = await asyncio.to_thread(
                        self.retriever.store.important_memories, now,
                        min_confidence=self._settings.extraction.min_confidence, limit=total_budget // 4,
                        card_id=self.card_id,
                    )
                else:
                    query = await self._retrieval_query(text)
                    memories = await self.retriever.retrieve(
                        query, card_id=self.card_id, has_diary=bool(diary),
                        render=partial(self.prompt.card.render, user=self.prompt.user),
                    )
            except Exception as exc:
                logger.warning("记忆检索未注入背景资料（%s）", type(exc).__name__)
            try:
                if dates:
                    dormant = await asyncio.to_thread(
                        self._dated_memories, [day for day in dates if day.isoformat() not in blocked_days],
                    )
            except Exception as exc:
                logger.warning("日期休眠记忆读取失败（%s）", type(exc).__name__)
            try:
                conflicts = await asyncio.to_thread(
                    self.retriever.store.pending_conflicts,
                    after=int(time()) - config.conflict_expiry_days * DAY_SECONDS, limit=config.thoughts_max_items,
                    card_id=self.card_id,
                )
            except Exception as exc:
                logger.warning("待问冲突读取失败（%s）", type(exc).__name__)
        # The recall pass may just have moved one of these facts into dormancy.
        facts = {memory.id: memory for memory in [*dormant, *memories]}
        context, snippets = self.prompt.prepare_memories(
            list(facts.values()), diaries=diary, diary_budget=config.dated_diary_max_chars, total_budget=total_budget,
        )
        return {
            "self_context": self_text, "bond_context": bond, "memory_context": context,
            "thoughts_context": self.prompt.prepare_thoughts(
                thoughts, conflicts, max_items=config.thoughts_max_items, max_chars=config.thoughts_max_chars,
            ),
        }, snippets

    async def respond_batch(
        self,
        messages: Sequence[Message],
        *,
        deliver: Callable[[str], Awaitable[str]] | None = None,
        reply_sender_id: str = "inner",
        refresh_card: bool = True,
        recovered: bool = False,
        expected_card_id: str | None = None,
        on_handled: Callable[[Sequence[Message]], None] | None = None,
        collect_followups: TurnFollowups | None = None,
    ) -> str | None:
        if not messages or not all(is_authorized(message, self.owner_id) for message in messages):
            return None
        async with self._lock:
            if refresh_card:
                self.refresh_card()
            if expected_card_id is not None and self.card_id != expected_card_id:
                raise CardChangedError
            ordinary = []
            reply = None
            for message in messages:
                command = self._commands.take(message, recovered=recovered, card_id=self.card_id)
                if command is None:
                    ordinary.append(message)
                    continue
                if ordinary:
                    await self._respond_turn(ordinary, deliver, reply_sender_id, on_handled=on_handled)
                    ordinary = []
                reply = await self._respond_turn((message,), deliver, reply_sender_id, command, on_handled=on_handled)
            if ordinary:
                reply = await self._respond_turn(
                    ordinary, deliver, reply_sender_id, on_handled=on_handled, collect_followups=collect_followups,
                )
            return reply

    async def _prepare(
        self, messages: Sequence[Message], *, important: bool, results: Sequence[dict] = (),
    ) -> tuple[str, list[dict], list[tuple[int, str]]]:
        text = "\n".join(message.text for message in messages)
        background, snippets = {}, []
        try:
            background, snippets = await self._prompt_background(messages, text, important=important)
        except Exception as exc:
            logger.warning("对话背景资料读取失败（%s）", type(exc).__name__)
        history = await self._prompt_history()
        now = datetime.fromtimestamp(self.clock(), self._settings.archive_timezone)
        prompt = self.prompt.build(
            history, text, now=now, time_awareness=self._settings.time_awareness, **background,
        )
        if self.memory and not important:
            prompt.insert(-1, {"role": "system", "content": RULE})
            if results:
                prompt.append({"role": "system", "content": result_prompt(results)})
        return text, prompt, snippets

    async def _draft(
        self, messages: Sequence[Message], *, important: bool, results: Sequence[dict] = (),
    ) -> tuple[str, str, list[tuple[int, str]]]:
        text, prompt, snippets = await self._prepare(messages, important=important, results=results)
        return text, await self.llm.complete(prompt), snippets

    async def _respond_turn(
        self, messages: Sequence[Message], deliver: Callable[[str], Awaitable[str]] | None,
        reply_sender_id: str, command: Command | None = None,
        *, on_handled: Callable[[Sequence[Message]], None] | None = None,
        collect_followups: TurnFollowups | None = None,
    ) -> str:
        card_name = self.prompt.card.text("name") if self.card_id is not None else None
        marker = ("dialogue" if command.dialogue else "receipt") if command else None
        sources = []
        tasks = []

        def archive(message: Message):
            source = replace(message, card_id=self.card_id, card_name=card_name, command=marker)
            self._append(source)
            if self.memory and command is None:
                tasks.append(self.memory.submit(source, sources.copy()))
            sources.append(source)

        for message in messages:
            archive(message)
        first = sources[0]
        self.last_reply_is_receipt = marker == "receipt"
        self._responding = True
        receipt = None
        try:
            if self.last_reply_is_receipt:
                managed_id = self.card_id if self.uses_managed_card else None
                receipt = await self._commands.execute(command, first, self.prompt.card, managed_id)
                reply = receipt.text
            else:
                if self.on_typing is not None:
                    self.on_typing(True)
                results = []
                while True:
                    text, reply, snippets = await self._draft(messages, important=marker == "dialogue", results=results)
                    calls = await collect_results(tasks)
                    followups = collect_followups() if collect_followups else ()
                    collect_followups = None
                    if not calls and not followups:
                        break
                    results.extend(calls)
                    for message in followups:
                        self._commands.take(message, recovered=False, card_id=self.card_id)
                        archive(message)
                    messages = [*messages, *followups]
            if on_handled is not None:
                on_handled(messages)
            source_ids = [message.message_id for message in messages]
            offered_at = int(time()) if receipt is not None and receipt.pending is not None else None
            reply_id = await deliver(reply) if deliver else uuid4().hex
            response = Message(
                bot=first.bot, platform=first.platform, chat_type="private", sender_id=reply_sender_id,
                message_id=reply_id, text=reply, ts=int(self.clock()), is_self=True, card_id=self.card_id,
                card_name=card_name, command=marker,
                reply_to=source_ids if receipt is None else None,
            )
            self._append(response)
            if receipt is not None:
                if offered_at is not None:
                    self._commands.open_confirmation(receipt.pending, offered_at)
            else:
                self._history.append((set(source_ids), _turn(text, response, first.ts)))
                if self.retriever and snippets:
                    await self.retriever.reinforce(snippets, reply, names=(self.prompt.user, self.prompt.card.text("name")))
            return reply
        finally:
            self._responding = False
            if not self.last_reply_is_receipt and self.on_typing is not None:
                self.on_typing(False)
            if receipt is not None and receipt.switched:
                self._follow_active = True
                self.refresh_card()

    def _append(self, message: Message) -> None:
        if self.archive is not None:
            self.archive.append(message)
            if self.on_archived is not None:
                self.on_archived(message)


def local_message(owner_id: str, text: str, platform: str = "cli") -> Message:
    return Message("inner", platform, "private", owner_id, uuid4().hex, text, int(time()), False)


def load_prompt(settings: Settings, card_path: Path | None = None) -> PromptBuilder:
    if card_path is None:
        with card_read_lock(settings.data_dir):
            active = read_active_card_id(settings.data_dir)
            card_path = settings.data_dir / card_file(active) if active is not None else settings.card
            return load_prompt(settings, card_path)
    card = Card.load(card_path)
    books = []
    embedded = card.data.get("character_book")
    if isinstance(embedded, dict):
        books.append(Lorebook.from_dict(embedded))
    if settings.lorebook and settings.lorebook.is_file():
        books.append(Lorebook.load(settings.lorebook))
    return PromptBuilder(
        card=card,
        user=settings.user_name,
        books=tuple(books),
        preset=Preset.load(settings.preset) if settings.preset else None,
        example_budget=settings.example_budget_chars,
        lore_budget=settings.lore_budget_chars,
        lore_scan_depth=settings.lore_scan_depth,
        retrieval=settings.retrieval,
    )


def conversation_llm(settings: Settings, prompt: PromptBuilder, *, fake: bool) -> LLM:
    return create_llm(settings, fake=fake, parameters=prompt.preset.parameters if prompt.preset else None)


def load_conversation(
    settings: Settings, *, fake: bool, card_path: Path | None = None, restore_history: bool = True,
    clock: Callable[[], float] | None = None,
) -> Conversation:
    follow_active = card_path is None
    active = version = None
    if follow_active:
        prepare_card_repository(settings.data_dir)
        with card_read_lock(settings.data_dir):
            active = read_active_card_id(settings.data_dir)
            path = settings.data_dir / card_file(active) if active is not None else settings.card
            version = _card_version(path) if active is not None else None
            prompt = load_prompt(settings, path)
    else:
        prompt = load_prompt(settings, card_path)
    card_id = active or card_id_for_name(prompt.card.text("name"))
    if card_path is not None:
        card_id = "preview-" + card_id_for_name(f"{card_path.resolve()}\n{prompt.card.text('name')}").removeprefix("card-")
    llm = conversation_llm(settings, prompt, fake=fake)
    archive = DailyArchive(settings.data_dir, settings.archive_timezone, legacy_card_id=card_id if follow_active else None)
    retriever = create_retriever(settings, fake=fake)
    judge = create_llm(settings, fake=fake, judge=True)
    embedder = FakeEmbedder(settings.embedding.dimensions) if fake else retriever.embedder if retriever else None
    return Conversation(
        settings, prompt, llm, archive=archive, restore_history=restore_history, retriever=retriever,
        card_id=card_id, follow_active=follow_active, card_version=version,
        judge=judge, command_embedder=embedder, clock=clock,
    )


class PrivateReplies:
    """One card's pending Web messages. Switches invalidate the entire conversation task."""

    def __init__(self, conversation: Conversation, typing, error):
        self.chat = conversation
        self.card = conversation.card_id
        self.inputs: list[Message] = []
        self.outputs: list[str] = []
        self.snippets = []
        self.live = LiveDialogue(conversation.llm, self.prepare, self.send, typing, error)
        self.memory_tasks: list[asyncio.Task] = []
        self.results: list[dict] = []
        self.executing = False
        if conversation.memory:
            self.live.before_decision = self._wait_memory
        self.finish: tuple[int, int] | None = None
        if conversation.retriever and self.card:
            self.live.on_thread = self._thread_decision

    def receive(self, message: Message):
        chat = self.chat
        if chat.card_id != self.card or not is_authorized(message, chat.owner_id):
            raise CardChangedError
        if self.outputs:
            self.inputs.clear()
            self.outputs.clear()
        chat._commands.take(message, recovered=False, card_id=self.card)
        source = replace(message, card_id=self.card, card_name=chat.prompt.card.text("name"))
        chat._append(source)
        if chat.memory:
            self.memory_tasks.append(chat.memory.submit(source, self.inputs.copy(), self._executing))
        self.inputs.append(source)
        self.inputs = self.inputs[-32:]
        self.live.receive(message.text)
        if self.executing:
            self.live._typing(True)

    def _executing(self, active: bool):
        self.executing = active
        if self.live.front and not self.live.front.done():
            self.live._typing(active)

    async def _wait_memory(self) -> bool:
        calls = await collect_results(self.memory_tasks)
        self.results.extend(calls)
        if calls:
            self.finish = None
        return bool(calls)

    async def prepare(self):
        _, prompt, self.snippets = await self.chat._prepare(self.inputs.copy(), important=False, results=self.results)
        self.live.threads = None
        if self.live.on_thread and self.live.pending:
            try:
                self.live.threads = await asyncio.to_thread(self.chat.retriever.store.open_threads, self.card)
            except Exception as exc:
                logger.warning("未完话题读取失败（%s）", type(exc).__name__)
        return prompt

    def _thread_decision(self, change: object, count: int, lines: list[str]) -> None:
        # A revision that keeps every unsent bubble up to the resuming one still settles the thread.
        if self.finish and lines[:self.finish[1]] != self.live.draft[:self.finish[1]]:
            self.finish = None
        if not isinstance(change, dict):
            return
        store = self.chat.retriever.store
        try:
            if change.keys() == {"wait"}:
                quote = change["wait"]
                if count > 0 and isinstance(quote, str) and 1 <= len(quote.strip()) <= 200:
                    for source in reversed(self.inputs[-count:]):
                        if quote.strip() == source.text.strip() and source.text == redact_archive_text(source.text):
                            store.keep_thread(self.card, source.message_id, quote.strip())
                            break
                return
            key = change.get("drop", change.get("resume"))
            # The prompt is JSON, where the ids of threads are strings.
            if isinstance(key, str) and key.isdecimal():
                key = int(key)
            if type(key) is not int or key not in self.live.threads:
                return
            if change.keys() == {"drop"}:
                store.close_thread(self.card, key)
            elif change.keys() == {"resume", "line"} and type(change["line"]) is int and change["line"] in (1, 2):
                self.finish = key, change["line"]
        except Exception as exc:
            logger.warning("未完话题更新失败（%s）", type(exc).__name__)

    def send(self, text: str):
        chat = self.chat
        chat.refresh_card()
        if chat.card_id != self.card:
            raise CardChangedError
        ids = [m.message_id for m in self.inputs]
        reply = Message("inner", "web", "private", "inner", uuid4().hex, text, int(chat.clock()), True,
                        card_id=self.card, card_name=chat.prompt.card.text("name"), reply_to=ids)
        chat._append(reply)
        if self.finish:
            key, remaining = self.finish
            self.finish = (key, remaining - 1) if remaining > 1 else None
            if not self.finish:
                try:
                    chat.retriever.store.close_thread(self.card, key)
                except Exception as exc:
                    logger.warning("未完话题收尾失败（%s）", type(exc).__name__)
        if self.outputs and chat._history and chat._history[-1][0] == set(ids):
            chat._history.pop()
        self.results.clear()
        self.outputs.append(text)
        chat._history.append((set(ids), _turn("\n".join(m.text for m in self.inputs),
                                             replace(reply, text="\n".join(self.outputs)), self.inputs[0].ts)))
        if chat.retriever and self.snippets:
            self.live._task(chat.retriever.reinforce(
                self.snippets, text, names=(chat.prompt.user, chat.prompt.card.text("name"))))
