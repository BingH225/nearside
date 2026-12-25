import asyncio
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timezone

import pytest

from app import __main__ as cli
from app.config import ReflectionSettings
from app.core.archive import DailyArchive
from app.core.dates import diary_week, last_closed_day, mentioned_dates, reflection_bounds
from app.core.messages import Message
from app.inner import conversation
from app.inner.conversation import load_conversation
from app.memory.data_repository import init_data_repository, switch_card, update_card
from app.memory.decay import DAY_SECONDS
from app.memory.store import SCHEMA_VERSION, Memory, MemoryStore, MergePlan
from app.reflection.prompts import MERGE, REFLECT, RESOLVE, WEEKLY
from app.reflection.service import Reflector

MERGE_PROMPT = MERGE.replace("{owner}", "小舟")
REFLECT_PROMPT = REFLECT.replace("{owner}", "小舟")
RESOLVE_PROMPT = RESOLVE.replace("{owner}", "小舟")

DAY = date(2026, 11, 26)
DIARY = "我把合成对话里关于纸飞机的事留在了今天的日记里。" * 5


def at(settings, timestamp):
    return datetime.fromisoformat(timestamp).replace(tzinfo=settings.reflection.zone)


def git(data, *args):
    return subprocess.run(["git", "-C", str(data), *args], check=True, text=True, capture_output=True).stdout


def add_message(settings, archive, card_id, timestamp, text, *, is_self=False, sender=None):
    message = Message(
        "inner", "qq", "private", sender or ("bot" if is_self else settings.owner_id),
        f"{card_id}-{timestamp}-{is_self}", text, int(at(settings, timestamp).timestamp()), is_self, card_id,
    )
    archive.append(message)
    return message


class Model:
    def __init__(self, answer=None):
        self.answer = answer or self.default
        self.calls = []

    @staticmethod
    def default(prompt, data):
        if prompt == WEEKLY:
            return {"summary": "合成的纸飞机周摘要。"}
        if prompt == MERGE_PROMPT:
            return {"relations": []}
        if prompt == RESOLVE_PROMPT:
            return {"resolutions": []}
        assert prompt.startswith(REFLECT_PROMPT)
        return {
            "diary": DIARY, "self": data["self"], "bond": data["bond"], "changes": [],
            "thoughts": ["下次再聊纸飞机。"],
        }

    async def complete(self, messages, *, json_mode=False):
        assert json_mode and [message["role"] for message in messages] == ["system", "user"]
        prompt, payload = messages[0]["content"], json.loads(messages[1]["content"])
        self.calls.append((prompt, payload))
        return json.dumps(self.answer(prompt, payload), ensure_ascii=False)


@pytest.fixture
def setup(settings, card_document):
    settings = replace(settings, embedding=replace(settings.embedding, dimensions=2))
    data = settings.data_dir
    init_data_repository(data)
    store = MemoryStore(data, settings.embedding)

    def install(card_id):
        source = data / f"{card_id}.json"
        source.write_text(json.dumps(card_document | {
            "data": card_document["data"] | {"name": f"小{card_id}"},
        }), encoding="utf-8")
        update_card(data, source, card_id)

    return settings, store, install


def runner(settings, store, llm=None, judge=None):
    archive = DailyArchive(settings.data_dir, settings.archive_timezone)
    return Reflector(settings, archive, store, llm or Model(), judge or Model())


async def test_reflection_leaves_dialogue_time_macros_literal(setup, card_document):
    settings, store, install = setup
    macros = "{{time}} {{date}} {{weekday}} {{idle_duration}}"
    card_document["data"]["description"] = macros
    install("a")
    model = Model()
    reflector = runner(settings, store, model)
    await reflector._reflect_card("a", DAY, [], set(), set())
    assert model.calls[0][1]["card"]["description"] == macros


@pytest.mark.parametrize(("timestamp", "wanted"), [
    ("2026-11-27T03:29:59", "2026-11-25"),
    ("2026-11-27T03:30:00", "2026-11-26"),
    ("2026-11-27T03:30:01", "2026-11-26"),
])
def test_logical_day(settings, timestamp, wanted):
    now = at(settings, timestamp).astimezone(timezone.utc)
    assert last_closed_day(now, settings.reflection).isoformat() == wanted
    start, end = reflection_bounds(DAY, settings.reflection)
    assert start == at(settings, "2026-11-26T03:30").timestamp()
    assert end == at(settings, "2026-11-27T03:30").timestamp()


def test_configurable_cutoff():
    config = ReflectionSettings(time="04:15", timezone="America/New_York")
    now = datetime.fromisoformat("2026-11-02T09:14:59+00:00")
    assert last_closed_day(now, config) == date(2026, 10, 31)
    start, end = reflection_bounds(date(2026, 10, 31), config)
    assert end - start == 25 * 3600


def test_chinese_date_mentions():
    assert mentioned_dates(
        "昨天上周三说过；10 月 28 号、11/28、2025-05-21、2024 年 2 月 29 日，4/31。",
        date(2026, 12, 1),
    ) == [date(2026, 11, 30), date(2026, 11, 25), date(2026, 10, 28), date(2026, 11, 28),
          date(2025, 5, 21), date(2024, 2, 29)]
    assert mentioned_dates("去年提过 12/31；前天、上星期天。", date(2026, 1, 2)) == [
        date(2025, 12, 31), date(2025, 12, 28),
    ]


async def test_v1_migration_uses_legacy_archive_sources_for_new_memories(setup):
    settings, store, install = setup
    install("a")
    archive = DailyArchive(settings.data_dir, settings.archive_timezone)
    recorded = add_message(settings, archive, "a", "2026-11-26T10:00", "合成的新证据")
    start, _ = reflection_bounds(DAY, settings.reflection)
    old = store.insert(Memory("合成旧事", "fact", start - DAY_SECONDS), (1, 0))
    new = store.insert(Memory(
        "合成更详细的旧事", "fact", start - DAY_SECONDS, source_msg_ids=(recorded.message_id,),
    ), (1, 0))
    store.insert(Memory(
        "合成的已遗忘条目", "fact", start, state="tombstone", source_msg_ids=("legacy-forgotten",),
    ), (0, 1))
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("DROP INDEX memories_source_at")
        db.execute("ALTER TABLE memories DROP COLUMN source_at")
        db.execute("ALTER TABLE memories DROP COLUMN paused")
        db.execute("ALTER TABLE memories DROP COLUMN pause_days")
        db.execute("DROP TABLE memory_conflicts")
        db.execute("DROP TABLE reflection_runs")
        db.execute("DROP TABLE suppressed_archive_sources")
        db.execute("PRAGMA user_version = 1")
    upgraded = MemoryStore(settings.data_dir, settings.embedding, initialize=False)
    assert upgraded.suppressed_source_ids() == {"legacy-forgotten"}
    judge = Model(lambda prompt, payload: {
        "relations": [{"old_id": old, "new_id": new, "relation": "new_contains_old"}],
    })
    assert await runner(settings, upgraded, judge=judge).run_day(DAY) == "completed"
    assert upgraded.get(old).state == "superseded" and upgraded.get(new).state == "active"
    with closing(sqlite3.connect(store.path)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)
        assert db.execute("SELECT DISTINCT paused, pause_days FROM memories").fetchall() == [(0, None)]


async def test_per_card_reflection_and_one_scoped_commit(setup):
    settings, store, install = setup
    data = settings.data_dir
    for card_id in ("a", "b", "idle"):
        install(card_id)
    memory = data / "memory"
    previous = memory / "a" / "diary" / "2026-11-25.md"
    previous.write_text("上一篇卡 A 合成日记", encoding="utf-8")
    staged = memory / "unrelated.md"
    staged.write_text("预先暂存的合成内容", encoding="utf-8")
    git(data, "add", str(staged))
    old_count = int(git(data, "rev-list", "--count", "HEAD"))

    def answer(prompt, payload):
        kind = "feat" if payload["card"]["name"] == "小a" else "fix"
        return Model.default(prompt, payload) | {
            "self": f"{{{{char}}}} {kind} 的合成自我认识",
            "bond": f"{{{{user}}}} {kind} 的合成关系",
            "changes": [{"type": kind, "text": f"来自 {kind} 卡的新材料。"}],
        }

    llm = Model(answer)
    reflector = runner(settings, store, llm)
    for card_id, stamp, text in (
        ("a", "2026-11-26T03:29:59", "前一逻辑日"),
        ("a", "2026-11-26T03:30:00", "卡 A 第一条"),
        ("b", "2026-11-27T03:29:59", "卡 B 最后一条"),
        ("idle", "2026-11-27T03:30:00", "下一逻辑日"),
    ):
        add_message(settings, reflector.archive, card_id, stamp, text)
    add_message(settings, reflector.archive, "a", "2026-11-26T03:30:01", "卡 A 回复", is_self=True)
    add_message(settings, reflector.archive, "idle", "2026-11-26T19:03", "其他用户", sender="500")

    assert await reflector.run_day(DAY) == "completed"
    assert await reflector.run_day(DAY) == "skipped"
    assert len(llm.calls) == 2
    a, b = [payload for _, payload in llm.calls]
    assert a["card"] == {"name": "小a", "description": "{{char}} 和 {{user}} 是朋友。", "personality": "性格从容。"}
    assert [item["text"] for item in a["messages"]] == ["卡 A 第一条", "卡 A 回复"]
    assert [item["text"] for item in b["messages"]] == ["卡 B 最后一条"]
    assert a["previous_diary"] == "上一篇卡 A 合成日记" and b["previous_diary"] == ""
    assert (memory / "a" / "diary" / f"{DAY}.md").read_text() == DIARY + "\n"
    assert (memory / "b" / "diary" / f"{DAY}.md").is_file()
    assert not (memory / "idle" / "diary" / f"{DAY}.md").exists()
    assert not (memory / "idle" / "self.md").read_text()
    assert "{{char}} feat" in (memory / "a" / "self.md").read_text()
    assert "{{user}} fix" in (memory / "b" / "bond.md").read_text()
    assert git(data, "rev-list", "--count", "HEAD").strip() == str(old_count + 1)
    body = git(data, "log", "-1", "--format=%B")
    assert body.startswith(f"fix: nightly reflection {DAY}\n")
    assert "a\n- feat: 来自 feat 卡的新材料。" in body and "b\n- fix: 来自 fix 卡的新材料。" in body
    assert f"\nReflection-Date: {DAY}\n" in body
    assert git(data, "diff", "--cached", "--name-only").splitlines() == ["memory/unrelated.md"]
    assert all(path.startswith(("memory/a/", "memory/b/")) for path in
               git(data, "diff-tree", "--name-only", "--no-commit-id", "-r", "HEAD").splitlines())


@pytest.mark.parametrize("retry_fits", [True, False])
async def test_overflow_retries_and_preserves_both_originals_on_second_failure(setup, retry_fits, caplog):
    settings, store, install = setup
    install("a")
    data = settings.data_dir
    path = data / "memory" / "a"
    (path / "self.md").write_text("旧 self\n", encoding="utf-8")
    (path / "bond.md").write_text("旧 bond\n", encoding="utf-8")

    def answer(prompt, payload):
        assert payload["self"] == "旧 self\n" and payload["bond"] == "旧 bond\n"
        return Model.default(prompt, payload) | {
            "self": "新 self" if prompt != REFLECT_PROMPT and retry_fits else "长" * 3005,
            "bond": "新 bond", "changes": [{"type": "feat", "text": "合成的改写记录。"}],
        }

    llm = Model(answer)
    reflector = runner(settings, store, llm)
    add_message(settings, reflector.archive, "a", "2026-11-26T10:00", "合成历史")
    assert await reflector.run_day(DAY) == "completed"
    assert len(llm.calls) == 2 and "self.md 超了 5 字，请压缩" in llm.calls[1][0]
    assert (path / "self.md").read_text() == ("新 self" if retry_fits else "旧 self\n")
    assert (path / "bond.md").read_text() == ("新 bond" if retry_fits else "旧 bond\n")
    assert (path / "diary" / f"{DAY}.md").is_file()
    assert json.loads((path / "thoughts.json").read_text()) == ["下次再聊纸飞机。"]
    assert git(data, "log", "-1", "--format=%s").startswith("feat:" if retry_fits else "chore:")
    assert ("保留原 self.md / bond.md" in caplog.text) is not retry_fits


async def test_latest_only_and_completed_no_change_day(setup):
    settings, store, install = setup
    install("a")
    llm = Model()
    reflector = runner(settings, store, llm)
    add_message(settings, reflector.archive, "a", "2026-11-25T10:00", "更早一天")
    now = at(settings, "2026-11-27T15:00")
    old_head = git(settings.data_dir, "rev-parse", "HEAD")
    assert await reflector.run_latest(now=now) == "completed"
    assert await reflector.run_latest(now=now) == "skipped"
    assert not llm.calls
    assert git(settings.data_dir, "rev-parse", "HEAD") == old_head
    assert store.reflection_run("2026-11-25") == (False, None)
    assert store.reflection_run("2026-11-26") == (True, None)
    assert not list((settings.data_dir / "memory/a/diary").glob("*.md"))


async def test_serve_starts_reflection_without_blocking_adapter(setup, monkeypatch):
    settings, store, install = setup
    install("a")
    reflector = runner(settings, store)
    add_message(settings, reflector.archive, "a", "2026-11-26T10:01", "启动补做的合成消息")
    run_latest = reflector.run_latest
    finished = asyncio.Event()

    async def catchup(*, now):
        assert await run_latest(now=at(settings, "2026-11-27T10:00")) == "completed"
        finished.set()

    def no_extractor(*args, **kwargs):
        raise ValueError("合成测试不运行抽取")

    monkeypatch.setattr(reflector, "run_latest", catchup)
    monkeypatch.setattr(cli, "create_reflector", lambda *a, **k: reflector)
    monkeypatch.setattr(cli, "create_extractor", no_extractor)

    class Adapter:
        conversation = load_conversation(settings, fake=True)

        async def run(self):
            assert not finished.is_set()
            await asyncio.wait_for(finished.wait(), timeout=10)

    adapter = Adapter()
    await cli.serve(settings, adapter.conversation, adapter=adapter, fake=False)
    assert store.reflection_run(str(DAY)) == (True, None)
    assert store.reflection_run("2026-11-25") == (False, None)


async def test_sunday_uses_week_diaries_including_output_and_isolates_broken_card(setup, caplog):
    settings, store, install = setup
    for card_id in ("a", "b", "c"):
        install(card_id)
    root = settings.data_dir / "memory"
    (root / "a/diary/2026-11-23.md").write_text("本周一日记", encoding="utf-8")
    (root / "a/diary/2026-11-22.md").write_text("上周日记", encoding="utf-8")

    def answer(prompt, payload):
        if prompt.startswith(REFLECT_PROMPT) and payload["card"]["name"] == "小b":
            return {"thoughts": "无效"}
        return Model.default(prompt, payload)

    llm = Model(answer)
    reflector = runner(settings, store, llm)
    sunday = date(2026, 11, 29)
    for card_id in ("a", "b"):
        add_message(settings, reflector.archive, card_id, "2026-11-29T13:00", "周日合成消息")
    assert await reflector.run_day(sunday) == "completed"
    assert await reflector.run_day(sunday) == "skipped"
    weekly, = [payload for prompt, payload in llm.calls if prompt == WEEKLY]
    assert weekly["diaries"] == {"2026-11-23": "本周一日记", str(sunday): DIARY}
    assert (root / "a/diary/2026-11-23.md").read_text() == "本周一日记"
    assert (root / "a/diary" / diary_week(sunday)).read_text() == "合成的纸飞机周摘要。\n"
    assert not list((root / "b/diary").glob("*.md")) and not list((root / "c/diary").glob("*.md"))
    assert "角色卡反思失败" in caplog.text


async def test_hook_rejection_rolls_back_only_reflection_work_and_allows_retry(setup, caplog):
    settings, store, install = setup
    install("a")
    data = settings.data_dir
    memory = data / "memory/a"
    before = git(data, "rev-parse", "HEAD")
    existing = (memory / "self.md").read_bytes()
    hook = data / ".git/hooks/pre-commit"
    original_hook = hook.read_bytes()
    hook.write_bytes(b"#!/bin/sh\nexit 1\n")
    llm = Model(lambda prompt, payload: Model.default(prompt, payload) | {"self": "反思写入的新文本"})
    reflector = runner(settings, store, llm)
    add_message(settings, reflector.archive, "a", "2026-11-26T11:00", "合成一次聊天")
    assert await reflector.run_day(DAY) == "failed"
    assert store.reflection_run(str(DAY)) == (False, None)
    assert git(data, "rev-parse", "HEAD") == before
    assert not git(data, "status", "--porcelain", "--", "memory/")
    assert not (memory / "diary" / f"{DAY}.md").exists()
    assert (memory / "self.md").read_bytes() == existing
    assert "反思未完成" in caplog.text
    hook.write_bytes(original_hook)
    assert await reflector.run_day(DAY) == "completed"
    assert await reflector.run_day(DAY) == "skipped"
    assert len(llm.calls) == 2


async def test_git_marker_recovers_pending_database_update_once(setup, monkeypatch):
    settings, store, install = setup
    install("a")
    llm = Model()
    reflector = runner(settings, store, llm)
    add_message(settings, reflector.archive, "a", "2026-11-26T11:00", "测试 Git 完成后异常")

    def fail_to_finish(*args):
        raise RuntimeError("synthetic DB failure")

    with monkeypatch.context() as patch:
        patch.setattr(store, "finish_reflection", fail_to_finish)
        assert await reflector.run_day(DAY) == "failed"
    head = git(settings.data_dir, "rev-parse", "HEAD")
    assert f"Reflection-Date: {DAY}" in git(settings.data_dir, "log", "-1", "--format=%B")
    assert store.reflection_run(str(DAY))[1] is not None
    assert await reflector.run_day(DAY) == "skipped"
    assert store.reflection_run(str(DAY)) == (True, None)
    assert git(settings.data_dir, "rev-parse", "HEAD") == head
    assert len(llm.calls) == 1


async def test_merge_four_relations_and_unoffered_ids(setup):
    settings, store, _ = setup
    start, end = reflection_bounds(DAY, settings.reflection)
    now = at(settings, "2026-11-27T03:31")
    vector_set = [(1, 0), (0, 1), (-1, 0), (0, -1)]
    old = [store.insert(Memory(f"合成旧事实 {index}", "fact", start - DAY_SECONDS), vector)
           for index, vector in enumerate(vector_set)]
    new = [store.insert(Memory(f"合成新事实 {index}", "fact", start - DAY_SECONDS, source_at=start), vector)
           for index, vector in enumerate(vector_set)]
    future = store.insert(Memory("隔天的事实", "fact", start, source_at=end), vector_set[0])
    tombstone = store.insert(Memory("墓碑旧事实", "fact", start, state="tombstone"), vector_set[0])

    def judge_relations(prompt, payload):
        assert prompt == MERGE_PROMPT
        assert [group["new"]["id"] for group in payload["groups"]] == new
        assert [[item["id"] for item in group["old_candidates"]] for group in payload["groups"]] == [
            [ident] for ident in old
        ]
        return {"relations": [
            {"old_id": before, "new_id": after, "relation": relation}
            for before, after, relation in zip(old, new, (
                "compatible", "conflict", "new_contains_old", "old_contains_new",
            ))
        ] + [
            {"old_id": old[0], "new_id": future, "relation": "new_contains_old"},
            {"old_id": old[1], "new_id": new[0], "relation": "old_contains_new"},
            {"old_id": tombstone, "new_id": new[0], "relation": "old_contains_new"},
            {"old_id": old[0], "new_id": True, "relation": "new_contains_old"},
            {"old_id": 99999, "new_id": new[0], "relation": "old_contains_new"},
        ]}

    judge = Model(judge_relations)
    reflector = runner(settings, store, judge=judge)
    assert await reflector.run_day(DAY, now=now) == "completed"
    assert await reflector.run_day(DAY, now=now) == "skipped"
    assert len(judge.calls) == 1
    assert [store.get(item).state for item in old] == ["active", "active", "superseded", "active"]
    assert [store.get(item).state for item in new] == ["active", "active", "active", "superseded"]
    assert store.get(old[2]).invalid_at == store.get(new[3]).invalid_at == int(now.timestamp())
    assert store.get(tombstone).state == "tombstone" and store.get(future).state == "active"
    pending, = store.pending_conflicts(after=0)
    assert (pending.old_id, pending.new_id) == (old[1], new[1])


async def test_conflicts_confirm_both_directions_and_expire(setup):
    settings, store, install = setup
    install("a")
    now = at(settings, "2026-11-27T03:31")
    ts = int(now.timestamp())
    old_new = [(store.insert(Memory("旧", "fact", ts - 17 * DAY_SECONDS), (1, 0)),
                store.insert(Memory("新", "fact", ts - 16 * DAY_SECONDS), (1, 0))) for _ in range(4)]
    store.finish_reflection("2026-11-11", MergePlan(
        ts - 16 * DAY_SECONDS, 0, [(a, b, "conflict") for a, b in old_new[3:]],
    ))
    store.finish_reflection("2026-11-24", MergePlan(
        ts - 2 * DAY_SECONDS, 0, [(a, b, "conflict") for a, b in old_new[:3]],
    ))
    pending = store.pending_conflicts(after=ts - 14 * DAY_SECONDS)

    def confirm(prompt, payload):
        assert prompt == RESOLVE_PROMPT
        assert [row["id"] for row in payload["conflicts"]] == [conflict.id for conflict in pending]
        assert [row["text"] for row in payload["messages"]] == ["合成的明确纠正"]
        return {"resolutions": [
            {"id": pending[0].id, "resolution": "confirmed_new"},
            {"id": pending[1].id, "resolution": "confirmed_old"},
            {"id": pending[2].id, "resolution": "unresolved"},
            {"id": 999, "resolution": "confirmed_old"},
        ]}

    reflector = runner(settings, store, judge=Model(confirm))
    add_message(settings, reflector.archive, "a", "2026-11-26T10:01", "合成的明确纠正")
    add_message(settings, reflector.archive, "a", "2026-11-26T10:02", "合成的角色回复", is_self=True)
    assert await reflector.run_day(DAY, now=now) == "completed"
    assert [tuple(store.get(item).state for item in pair) for pair in old_new] == [
        ("superseded", "active"), ("active", "superseded"), ("active", "active"), ("active", "active"),
    ]
    assert store.pending_conflicts(after=0) == pending[2:]
    with closing(store._connect()) as db:
        assert [tuple(row) for row in db.execute(
            "SELECT resolution, closed_at FROM memory_conflicts ORDER BY id",
        )] == [("expired", ts), ("confirmed_new", ts), ("confirmed_old", ts), (None, None)]


async def test_prompt_slots_use_fresh_active_card_and_shared_conflicts(setup, monkeypatch):
    settings, store, install = setup
    install("a")
    install("b")
    data = settings.data_dir
    clock = int(at(settings, "2026-11-26T21:30").timestamp())
    monkeypatch.setattr(conversation, "time", lambda: clock)

    class ChatModel:
        calls = []

        async def complete(self, messages):
            self.calls.append(messages)
            return "合成的白天回复。"

    model = ChatModel()
    monkeypatch.setattr(conversation, "create_llm", lambda *a, **k: model)
    chat = load_conversation(settings, fake=True)
    for card_id in ("a", "b"):
        root = data / f"memory/{card_id}"
        (root / "self.md").write_text(f"{card_id} 的自我认识 {{{{char}}}}")
        (root / "bond.md").write_text(f"{card_id} 和 {{{{user}}}} 的关系")
        (root / "thoughts.json").write_text(json.dumps([f"{card_id} 想对 {{{{user}}}} 说"]))
    old_id = store.insert(Memory("{{user}} 旧陈述", "fact", clock), (1, 0))
    new_id = store.insert(Memory("{{user}} 新陈述", "fact", clock), (1, 0))
    store.finish_reflection("2026-11-25", MergePlan(clock, 0, [(old_id, new_id, "conflict")]))

    def contents():
        return [message["content"] for message in model.calls[-1]]

    await chat.respond(add_message(settings, chat.archive, "a", "2026-11-26T21:29:01", "A 当前私聊"))
    assert contents()[3:10] == [
        "两人在书房里。", "自我认识\na 的自我认识 小a", "我和 小舟 之间\na 和 小舟 的关系",
        "背景资料\n- 小舟 旧陈述\n- 小舟 新陈述",
        "早上好。", "早，小舟。", "想对 小舟 说的话\n- 待确认：小舟 旧陈述 / 小舟 新陈述\n- a 想对 小舟 说",
    ]

    switch_card(data, "b")
    await chat.respond(add_message(settings, chat.archive, "b", "2026-11-26T21:29:02", "B 当前私聊"))
    assert "自我认识\nb 的自我认识 小b" in contents()
    assert "我和 小舟 之间\nb 和 小舟 的关系" in contents()
    assert "想对 小舟 说的话\n- 待确认：小舟 旧陈述 / 小舟 新陈述\n- b 想对 小舟 说" in contents()
    assert "A 当前私聊" not in contents()

    (data / "memory/b/self.md").write_text("更新后的自我认识")
    (data / "memory/b/bond.md").write_text(" \n")
    (data / "memory/b/thoughts.json").write_text("[]")
    await chat.respond(add_message(settings, chat.archive, "b", "2026-11-26T21:29:03", "B 再发一条"))
    assert "自我认识\n更新后的自我认识" in contents()
    assert not any(text.startswith("我和 小舟 之间") for text in contents())
    assert "想对 小舟 说的话\n- 待确认：小舟 旧陈述 / 小舟 新陈述" in contents()

    (data / "memory/b/self.md").unlink()
    store.finish_reflection("2026-11-26", MergePlan(clock + 1, clock + 1))
    await chat.respond(add_message(settings, chat.archive, "b", "2026-11-26T21:29:04", "B 最后一条"))
    assert not any(text.startswith(("自我认识", "我和 小舟 之间", "想对 小舟 说的话")) for text in contents())


async def test_date_prompt_prefers_daily_then_week_and_reactivates_used_dormant_only(
    setup, monkeypatch, ranked_retrieval,
):
    settings, store, install = setup
    install("a")
    install("b")
    day = date(2026, 11, 28)
    clock = int(at(settings, "2026-11-29T02:15").timestamp())
    stamp = int(at(settings, "2026-11-28T00:00").timestamp())
    monkeypatch.setattr(conversation, "time", lambda: clock)
    retrieval = replace(settings.retrieval, max_total_chars=145, max_entry_chars=40)
    settings = replace(settings, retrieval=retrieval, reflection=replace(settings.reflection, dated_diary_max_chars=55))
    memory_dir = settings.data_dir / "memory"
    daily = memory_dir / f"a/diary/{day}.md"
    daily.write_text("{{char}} 日记：" + "合成旧事" * 40)
    (daily.parent / diary_week(day)).write_text("{{user}} 的合成周摘要，含这天的事。")
    (memory_dir / f"b/diary/{day}.md").write_text("另一张卡的日记")
    used = store.insert(Memory("{{user}} 做了绿色纸飞机", "event", stamp, state="dormant", strength=0.04), (1, 0))
    unused = store.insert(Memory("蓝色长尾鱼", "event", stamp, state="dormant", strength=0.04), (1, 0))
    for state in ("trash", "tombstone", "superseded"):
        store.insert(Memory(f"不可见 {state}", "event", stamp, state=state), (1, 0))
    store.insert(Memory("另一天的休眠记忆", "event", stamp - 1, state="dormant"), (1, 0))
    store.insert(Memory("金丝雀", "event", stamp, state="dormant", is_canary=True), (1, 0))

    class ChatModel:
        calls = []

        async def complete(self, messages):
            self.calls.append(messages)
            return "记得你做了绿色纸飞机。"

    model = ChatModel()
    monkeypatch.setattr(conversation, "create_llm", lambda *a, **k: model)
    chat = load_conversation(settings, fake=True)

    def request(ind, text):
        return Message("inner", "qq", "private", settings.owner_id, str(ind), text, clock, False)

    await chat.respond(request(1, "昨天聊过什么？"))
    context = next(message["content"] for message in model.calls[-1] if message["content"].startswith("背景资料"))
    assert "日记资料（2026-11-28）" in context and "小a 日记" in context
    assert "小舟 做了绿色纸飞机" in context and "蓝色长尾鱼" in context
    assert all(text not in context for text in ("不可见", "金丝雀", "另一天", "周摘要", "另一张卡"))
    assert len(context) <= 145
    assert (store.get(used).state, store.get(used).recall_count) == ("active", 1)
    assert store.get(unused).state == "dormant"
    assert all("日记资料" not in message.text for message in chat.archive.private_messages(clock - 1, clock + 5))

    daily.unlink()
    await chat.respond(request(2, "11/28 那天呢？"))
    contents = [message["content"] for message in model.calls[-1]]
    assert any(f"日记资料（{diary_week(day)}）" in content and "小舟 的合成周摘要" in content for content in contents)
    assert all("小a 日记" not in content for content in contents)
    await chat.respond(request(3, "之后再聊。"))
    assert all("日记资料" not in message["content"] for message in model.calls[-1])


def test_reflect_command_uses_explicit_date_and_rejects_invalid_iso(setup, monkeypatch, capsys):
    settings, store, install = setup
    install("a")
    reflector = runner(settings, store)
    add_message(settings, reflector.archive, "a", "2026-11-26T10:01", "手动反思的合成消息")
    def no_extractor(*args):
        raise ValueError("合成测试不运行抽取")

    monkeypatch.setattr(cli, "create_extractor", no_extractor)
    monkeypatch.setattr(cli, "create_reflector", lambda *a, **k: reflector)

    args = ["app", "reflect", "--data-dir", str(settings.data_dir), "--date"]
    monkeypatch.setattr(sys, "argv", [*args, "20261126"])
    with pytest.raises(SystemExit, match="2"):
        cli.main()
    assert "YYYY-MM-DD" in capsys.readouterr().err
    monkeypatch.setattr(sys, "argv", [*args, "2026-11-26"])
    cli.main()
    cli.main()
    output = capsys.readouterr().out
    assert "2026-11-26 反思完成" in output and "2026-11-26 反思已跳过" in output


async def test_pause_blocks_diary_and_week_but_keeps_relationship_background(setup):
    settings, store, install = setup
    install("a")
    root = settings.data_dir / "memory/a"
    (root / "bond.md").write_text("合成旧关系")
    (root / "thoughts.json").write_text('["合成旧想法"]')
    (root / "diary/2026-11-25.md").write_text("暂停日期的日记")
    (root / "diary" / diary_week(DAY)).write_text("暂停日期所在周的摘要")
    key = store.insert(Memory("暂停的事实", "fact", 1, paused=True), (1, 0))
    with closing(store._connect()) as db, db:
        db.execute("UPDATE memories SET pause_days = ? WHERE id = ?", ('["2026-11-25"]', key))

    chat = load_conversation(settings, fake=True)
    message = add_message(settings, chat.archive, "a", "2026-11-26T12:00", "11/25 和 11/26")
    background, _ = await chat._prompt_background([message], message.text)
    assert background["bond_context"] == "合成旧关系"
    assert "合成旧想法" in background["thoughts_context"]
    assert "暂停日期" not in background["memory_context"]

    def answer(prompt, payload):
        assert payload["bond"] == "合成旧关系" and not payload["previous_diary"]
        return Model.default(prompt, payload) | {"bond": "合成新关系", "thoughts": ["合成新想法"]}

    model = Model(answer)
    assert await runner(settings, store, model).run_day(DAY) == "completed"
    assert (root / "bond.md").read_text() == "合成新关系"
    assert json.loads((root / "thoughts.json").read_text()) == ["合成新想法"]
