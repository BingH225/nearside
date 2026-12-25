import asyncio
import json
import logging
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from time import time

from app.config import Settings
from app.core.archive import DailyArchive, without_source_turns
from app.core.dates import DAY, diary_week, last_closed_day, reflection_bounds
from app.core.messages import Message, is_authorized, is_qq_system_message
from app.llm.deepseek import LLM, LLMError, create_llm
from app.memory.data_pre_commit import MAX_CHARS
from app.memory.data_repository import (
    DataCommitError, commit_reflection, reflection_card_ids, reflection_commit_exists, reflection_lock,
)
from app.memory.decay import DAY_SECONDS
from app.memory.extract import Extractor
from app.memory.store import MemoryStore, MergePlan
from app.persona.card import Card
from app.persona.registry import card_file, card_read_lock
from app.reflection.cleanup import MemoryCleaner
from app.reflection.files import card_memory_dir, read_text
from app.reflection.gate import NightGate
from app.reflection.merge import Merger
from app.reflection.profile import PROFILE_JSON, PROFILE_MD, ProfileBuilder, create_profile_builder
from app.reflection.prompts import REFLECT, WEEKLY, complete_object

logger = logging.getLogger(__name__)
CHANGE_PRIORITY = ("fix", "feat", "chore")
FileUpdates = dict[str, tuple[str | None, str]]


@dataclass(frozen=True)
class Reflection:
    diary: str
    self_text: str
    bond: str
    changes: list[tuple[str, str]]
    thoughts: list[str]

    @classmethod
    def parse(cls, result: dict) -> "Reflection":
        diary, self_text, bond = (result.get(key) for key in ("diary", "self", "bond"))
        if any(not isinstance(value, str) for value in (diary, self_text, bond)):
            raise LLMError("反思缺少 diary、self 或 bond 文本")
        if not 100 <= len(diary.strip()) <= 300:
            raise LLMError("日记应为 100–300 字")
        thoughts = result.get("thoughts")
        if not isinstance(thoughts, list) or any(not isinstance(text, str) for text in thoughts):
            raise LLMError("反思缺少 thoughts 字符串数组")
        changes = result.get("changes")
        if not isinstance(changes, list) or len(changes) > 3:
            raise LLMError("反思需要提供最多三条 changes")
        notes = []
        for change in changes:
            if not isinstance(change, dict) or change.get("type") not in CHANGE_PRIORITY:
                raise LLMError("反思 changes 分类无效")
            text = change.get("text")
            if not isinstance(text, str) or len(text.strip().splitlines()) != 1:
                raise LLMError("反思 changes 每条须为一行非空文字")
            notes.append((change["type"], text.strip()))
        # A JSON string may still contain an unpaired surrogate.
        for value in (diary, self_text, bond, *thoughts, *(text for _, text in notes)):
            value.encode("utf-8")
        return cls(diary.strip(), self_text, bond, notes, thoughts)

    def overflow(self, *, include_bond: bool) -> dict[str, int]:
        entries = {"self.md": self.self_text}
        if include_bond:
            entries["bond.md"] = self.bond
        return {name: len(text) - MAX_CHARS for name, text in entries.items() if len(text) > MAX_CHARS}


def _previous_diary(directory: Path, day: date, blocked_days: set[str]) -> str:
    for path in sorted(directory.glob("????-??-??.md"), reverse=True):
        try:
            previous = date.fromisoformat(path.stem)
        except ValueError:
            continue
        if previous < day and path.stem not in blocked_days and (text := read_text(path)) and text.strip():
            return text
    return ""


def _commit_message(day: date, notes: dict[str, list[tuple[str, str]]], cleanup_state: tuple[int, bool]) -> str:
    kinds = {kind for changes in notes.values() for kind, _ in changes}
    kind = next((value for value in CHANGE_PRIORITY if value in kinds), "chore")
    sections = [f"{kind}: nightly reflection {day}"]
    sections.extend(f"{card_id}\n" + "\n".join(
        f"- {kind}: {text}" for kind, text in changes
    ) for card_id, changes in sorted(notes.items()))
    sections.append(f"Reflection-Date: {day}")
    generation, pending = cleanup_state
    sections.append(f"Reflection-Cleanup: {'pending' if pending else generation}")
    return "\n\n".join(sections)


class Reflector:
    def __init__(
        self, settings: Settings, archive: DailyArchive, store: MemoryStore, llm: LLM, judge: LLM,
        *, extractor: Extractor | None = None, cleanup_judge: LLM | None = None,
        profiler: ProfileBuilder | None = None,
    ) -> None:
        self.settings = settings
        self.archive = archive
        self.store = store
        self.llm = llm
        self.merger = Merger(settings, store, judge)
        self.cleaner = MemoryCleaner(settings, store, cleanup_judge or judge)
        self.extractor = extractor
        self.profiler = profiler
        self.night_gate = profiler.night_gate if profiler is not None else NightGate(settings)

    async def _reflect_card(
        self, card_id: str, day: date, messages: list[Message], blocked_days: set[str],
        paused_days: set[str],
    ) -> tuple[FileUpdates, list[tuple[str, str]]]:
        data_dir = self.settings.data_dir
        memory = card_memory_dir(data_dir, card_id)
        diary = memory / "diary" / f"{day}.md"

        def snapshot():
            with card_read_lock(data_dir):
                if read_text(diary) is not None:
                    return None
                return (
                    Card.load(data_dir / card_file(card_id)),
                    read_text(memory / "self.md"),
                    read_text(memory / "bond.md") if not blocked_days else None,
                    read_text(memory / "thoughts.json") if not blocked_days else None,
                    _previous_diary(diary.parent, day, blocked_days | paused_days),
                )

        existing = await asyncio.to_thread(snapshot)
        if existing is None:
            return {}, []
        card, self_text, bond, thoughts, previous = existing
        payload = {
            "logical_day": day.isoformat(), "user_name": self.settings.user_name,
            "card": {key: card.text(key) for key in ("name", "description", "personality")},
            "self": self_text or "", "bond": bond or "", "previous_diary": previous,
            "messages": [
                {"speaker": "{{char}}" if message.is_self else "{{user}}", "text": message.text, "ts": message.ts}
                for message in messages
            ],
        }
        prompt = REFLECT.replace("{owner}", self.settings.user_name)
        result = Reflection.parse(await complete_object(self.llm, prompt, payload))
        keep_original = False
        if over := result.overflow(include_bond=not blocked_days):
            retry = "、".join(f"{name} 超了 {count} 字" for name, count in over.items())
            try:
                result = Reflection.parse(await complete_object(
                    self.llm, f"{prompt}\n{retry}，请压缩到每份不超过 {MAX_CHARS} 字。", payload,
                ))
                keep_original = bool(result.overflow(include_bond=not blocked_days))
            except Exception as exc:
                keep_original = True
                logger.warning("反思压缩重试失败（%s，%s，%s）", day, card_id, type(exc).__name__)
            if keep_original:
                logger.warning("反思保留原 self.md / bond.md（%s，%s）", day, card_id)
        entries = [(diary, None, result.diary + "\n")]
        if not blocked_days:
            entries.append(
                (memory / "thoughts.json", thoughts, json.dumps(result.thoughts, ensure_ascii=False, indent=2) + "\n"),
            )
        if not keep_original:
            entries.append((memory / "self.md", self_text, result.self_text))
            if not blocked_days:
                entries.append((memory / "bond.md", bond, result.bond))
        files = {
            path.relative_to(data_dir).as_posix(): (old, new)
            for path, old, new in entries if (old or "") != new
        }
        notes = result.changes if not keep_original else []
        return files, notes or [("chore", "记录日记。" if blocked_days else "记录日记和心里话。")]

    async def _compress_week(
        self, card_id: str, day: date, updates: FileUpdates, blocked_days: set[str],
    ) -> FileUpdates:
        if day.weekday() != 6:
            return {}
        data_dir = self.settings.data_dir
        directory = card_memory_dir(data_dir, card_id) / "diary"
        path = directory / diary_week(day)

        def week_diaries() -> tuple[str | None, dict[str, str]]:
            with card_read_lock(data_dir):
                existing = read_text(path)
                diaries = {}
                for index in range(6, -1, -1):
                    value = (day - timedelta(days=index)).isoformat()
                    daily = directory / f"{value}.md"
                    key = daily.relative_to(data_dir).as_posix()
                    if value in blocked_days and key not in updates:
                        continue
                    text = updates[key][1] if key in updates else read_text(daily)
                    if text and text.strip():
                        diaries[value] = text.strip()
            return existing, diaries

        old, diaries = await asyncio.to_thread(week_diaries)
        if old is not None or not diaries:
            return {}
        output = await complete_object(self.llm, WEEKLY, {"diaries": diaries})
        summary = output.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            raise LLMError("反思周摘要缺少 summary 文本")
        summary.encode("utf-8")
        return {path.relative_to(data_dir).as_posix(): (None, summary.strip() + "\n")}

    def _archive_day(
        self, start: int, end: int, excluded: set[str],
    ) -> tuple[list[Message], dict[str, list[Message]]]:
        owner_messages, by_card = [], defaultdict(list)
        archive = [
            message for message in self.archive.private_messages(start, end)
            if message.command != "receipt" and not is_qq_system_message(message, self.settings.qq_system_texts)
            and (message.is_self or is_authorized(message, self.settings.owner_id))
        ]
        for message in without_source_turns(archive, excluded):
            if not message.is_self:
                owner_messages.append(message)
            if message.card_id is not None:
                by_card[message.card_id].append(message)
        owner_messages.sort(key=lambda message: message.ts)
        for messages in by_card.values():
            messages.sort(key=lambda message: message.ts)
        return owner_messages, dict(by_card)

    def _already_completed(self, day: str) -> bool:
        found, pending = self.store.reflection_run(day)
        if not found:
            return False
        if pending is None:
            return True
        if reflection_commit_exists(self.settings.data_dir, day):
            self.store.finish_reflection(day, pending)
            return True
        self.store.discard_prepared_reflection(day)
        return False

    def _publish(
        self, day: date, updates: FileUpdates, notes: dict[str, list[tuple[str, str]]], plan: MergePlan,
        cleanup_state: tuple[int, bool],
    ) -> None:
        day_text = day.isoformat()
        self.night_gate.check_core()
        if cleanup_state != self.store.cleanup_state():
            raise RuntimeError("反思期间有新的记忆清理任务")
        if self.profiler is not None and {PROFILE_JSON, PROFILE_MD} <= updates.keys():
            try:
                accepted = self.profiler.accept_candidate(updates)
            except Exception as exc:
                logger.warning("夜间画像代码关卡未完成（%s，%s）", day, type(exc).__name__)
                accepted = False
            if not accepted:
                del updates[PROFILE_JSON], updates[PROFILE_MD]
        if updates:
            self.store.prepare_reflection(day_text, plan)
            try:
                commit_reflection(self.settings.data_dir, updates, _commit_message(day, notes, cleanup_state))
            except Exception:
                if not reflection_commit_exists(self.settings.data_dir, day_text):
                    self.store.discard_prepared_reflection(day_text)
                raise
        self.store.finish_reflection(day_text, plan)
        if self.profiler is not None:
            try:
                self.profiler.publish(updates, cleanup_state=cleanup_state)
            except Exception as exc:
                logger.warning("夜间画像发布失败（%s，%s）", day, type(exc).__name__)

    async def _run(self, day: date, now: int) -> bool:
        await asyncio.to_thread(self.night_gate.check_core)
        if await asyncio.to_thread(self._already_completed, day.isoformat()):
            return False
        start, end = reflection_bounds(day, self.settings.reflection)
        cleanup_state = await asyncio.to_thread(self.store.cleanup_state)
        excluded = await asyncio.to_thread(self.store.suppressed_source_ids)
        blocked_days = await asyncio.to_thread(self.store.pending_cleanup_days)
        owner_messages, by_card = await asyncio.to_thread(self._archive_day, start, end, excluded)
        cards = await asyncio.to_thread(reflection_card_ids, self.settings.data_dir)
        paused_days = {card: await asyncio.to_thread(self.store.paused_days, card) for card in cards}
        updates, notes = {}, {}
        for card_id in cards:
            messages = by_card.get(card_id, [])
            if not messages:
                continue
            try:
                files, changes = await self._reflect_card(card_id, day, messages, blocked_days, paused_days[card_id])
                if files:
                    updates.update(files)
                    notes[card_id] = changes
            except Exception as exc:
                logger.warning("角色卡反思失败（%s，%s，%s）", day, card_id, type(exc).__name__)

        if self.extractor:
            try:
                await self.extractor.run_pending(force=True, now=now, until=end)
            except Exception as exc:
                logger.warning("反思前抽取未完成（%s，%s）", day, type(exc).__name__)
        plan = await self.merger.plan(start, end, owner_messages, now)

        for card_id in cards if day.weekday() == 6 else ():
            try:
                weekly = await self._compress_week(card_id, day, updates, blocked_days | paused_days[card_id])
                if weekly:
                    updates.update(weekly)
                    notes.setdefault(card_id, []).append(("chore", "整理本周日记。"))
            except Exception as exc:
                logger.warning("角色卡周摘要失败（%s，%s，%s）", day, card_id, type(exc).__name__)

        if self.profiler is not None and not cleanup_state[1]:
            try:
                updates.update(await self.profiler.prepare(plan))
            except Exception as exc:
                logger.warning("夜间画像提炼或门控失败（%s，%s）", day, type(exc).__name__)
        if excluded != await asyncio.to_thread(self.store.suppressed_source_ids) or (
            blocked_days != await asyncio.to_thread(self.store.pending_cleanup_days)
        ):
            raise RuntimeError("反思期间有新的记忆清理任务")

        # Cancellation must not release the process lock while the Git/SQLite writes are running.
        publish = asyncio.create_task(asyncio.to_thread(self._publish, day, updates, notes, plan, cleanup_state))
        try:
            await asyncio.shield(publish)
        except asyncio.CancelledError:
            await publish
            raise
        logger.info("夜间反思已完成（%s，%d 张卡）", day, len(notes))
        return True

    async def _maintain_memories(self, day: date, now: int, *, reflection_finished: bool) -> bool:
        success = True
        try:
            # Keep this day's cleanup in the queue until a retried reflection can also exclude it.
            await self.cleaner.run(keep_from=day + DAY if reflection_finished else day)
        except Exception as exc:
            logger.warning("夜间记忆清理未完成（%s，%s）", day, type(exc).__name__)
            success = False
        before = now - self.settings.reflection.trash_retention_days * DAY_SECONDS
        purge = asyncio.create_task(asyncio.to_thread(self.store.purge_trash, before))
        try:
            if purged := await asyncio.shield(purge):
                logger.info("已清除 %d 条过期回收站记忆", purged)
        except asyncio.CancelledError:
            await asyncio.gather(purge, return_exceptions=True)
            raise
        except Exception as exc:
            logger.warning("夜间回收站维护未完成（%s，%s）", day, type(exc).__name__)
            success = False
        return success

    async def run_day(self, day: date, *, now: datetime | None = None) -> str:
        try:
            with reflection_lock(self.settings.data_dir) as acquired:
                if not acquired:
                    logger.info("已有夜间反思在运行（%s）", day)
                    return "skipped"
                timestamp = int(now.timestamp() if now is not None else time())
                try:
                    completed = await self._run(day, timestamp)
                except DataCommitError:
                    logger.warning("夜间反思未完成，数据仓库提交失败，文件已回退（%s）", day)
                    result = "failed"
                except Exception as exc:
                    logger.warning("夜间反思未完成（%s，%s）", day, type(exc).__name__)
                    result = "failed"
                else:
                    result = "completed" if completed else "skipped"
                maintained = await self._maintain_memories(day, timestamp, reflection_finished=result != "failed")
                return result if maintained else "failed"
        except Exception as exc:
            logger.warning("夜间反思运行失败（%s，%s）", day, type(exc).__name__)
            return "failed"

    async def run_latest(self, *, now: datetime | None = None) -> str:
        now = now or datetime.now(timezone.utc)
        return await self.run_day(last_closed_day(now, self.settings.reflection), now=now)

    async def run(self) -> None:
        config = self.settings.reflection
        while True:
            now = datetime.now(timezone.utc)
            day = last_closed_day(now, config)
            await self.run_latest(now=now)
            _, next_cutoff = reflection_bounds(day + DAY, config)
            await asyncio.sleep(max(0, next_cutoff - time()))


def create_reflector(settings: Settings, *, extractor: Extractor | None = None) -> Reflector:
    store = MemoryStore(settings.data_dir, settings.embedding, initialize=False, allow_embedding_mismatch=True)
    config = settings.reflection
    llm = create_llm(replace(settings, model=config.model or settings.model), fake=False)
    judge = create_llm(replace(settings, judge_model=config.judge_model or settings.judge_model), fake=False, judge=True)
    cleanup_judge = (
        create_llm(settings, fake=False, judge=True) if config.judge_model not in (None, settings.judge_model) else judge
    )
    archive = DailyArchive(settings.data_dir, settings.archive_timezone)
    profiler = create_profile_builder(settings, store)
    return Reflector(
        settings, archive, store, llm, judge, extractor=extractor, cleanup_judge=cleanup_judge, profiler=profiler,
    )
