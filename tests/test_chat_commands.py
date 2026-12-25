import json
import sqlite3
import subprocess
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime

import pytest

from app.core.archive import DailyArchive
from app.core.dates import diary_week
from app.core.messages import Message
from app.inner import commands, conversation
from app.inner.commands import REWRITE
from app.inner.conversation import load_conversation
from app.llm.deepseek import FakeLLM, LLMError
from app.memory import retrieve
from app.memory.data_repository import commit_reflection, init_data_repository, update_card
from app.memory.decay import DAY_SECONDS
from app.memory.extract import Extractor
from app.memory.store import Memory, MemoryStore, MergePlan
from app.persona.card import Card
from app.persona.registry import read_active_card_id
from app.reflection.cleanup import CLEANUP
from app.reflection.prompts import MERGE, REFLECT, RESOLVE
from app.reflection.service import Reflector

MERGE_PROMPT = MERGE.replace("{owner}", "新称呼")
REFLECT_PROMPT = REFLECT.replace("{owner}", "新称呼")
RESOLVE_PROMPT = RESOLVE.replace("{owner}", "新称呼")

SOURCE_DAY = date(2026, 11, 26)
FORGOTTEN = "粉色纸飞机"
KEEP = "窗边摆着一盆薄荷。"


class Model(FakeLLM):
    def __init__(self):
        self.dialogues = []
        self.rewrites = []
        self.cleanup = []
        self.reflections = []
        self.fail_cleanup = False

    async def complete(self, messages, *, json_mode=False):
        if not json_mode:
            self.dialogues.append(messages)
            return await super().complete(messages)
        prompt, payload = messages[0]["content"], json.loads(messages[1]["content"])
        if prompt == REWRITE:
            self.rewrites.append(payload)
            if payload["text"] == "备用原文":
                return "{}"
            response = {"text": f"{{{{user}}}} 提到{payload['text']}。", "type": "update", "scene": None}
        elif prompt == CLEANUP:
            self.cleanup.append(payload)
            if self.fail_cleanup:
                raise LLMError("合成清理失败")
            response = {"remove": [item["id"] for item in payload["segments"] if FORGOTTEN in item["text"]]}
        elif prompt in (MERGE_PROMPT, RESOLVE_PROMPT):
            response = {"relations": [], "resolutions": []}
        elif prompt == REFLECT_PROMPT:
            self.reflections.append(payload)
            response = {
                "diary": KEEP * 12,
                "self": payload["self"], "bond": payload["bond"], "changes": [], "thoughts": [KEEP],
            }
        else:
            raise AssertionError("合成客户端收到意外提示词")
        return json.dumps(response, ensure_ascii=False)


@pytest.fixture
def setup(settings, card_document, monkeypatch):
    settings = replace(settings, user_name="新称呼", embedding=replace(settings.embedding, dimensions=2))
    data = settings.data_dir
    init_data_repository(data)
    for card_id, name in (("rain", "小雨"), ("mist", "小雨二号")):
        source = data / f"{card_id}.json"
        Card(card_document | {"data": card_document["data"] | {"name": name}}).export(source)
        update_card(data, source, card_id)
    store = MemoryStore(data, settings.embedding)
    now = int(datetime(2026, 12, 1, 15, tzinfo=settings.reflection.zone).timestamp())
    model = Model()
    models = []
    def create_llm(*args, judge=False, **kwargs):
        models.append(judge)
        return model

    monkeypatch.setattr(conversation, "create_llm", create_llm)
    monkeypatch.setattr(conversation, "time", lambda: now)
    monkeypatch.setattr(commands, "time", lambda: now)
    monkeypatch.setattr(retrieve, "time", lambda: now)
    chat = load_conversation(settings, fake=True)
    assert models == [False, True]
    return settings, store, chat, model, now


def message(setup, text, key="request", *, timestamp=None):
    settings, _, _, _, now = setup
    return Message("inner", "qq", "private", settings.owner_id, key, text, timestamp or now, False)


async def send(setup, text, key="request"):
    return await setup[2].respond(message(setup, text, key))


def git(data, *args):
    return subprocess.run(
        ["git", "-C", str(data), *args], text=True, capture_output=True, check=True,
    ).stdout.strip()


def reflector(setup):
    settings, store, chat, model, _ = setup
    return Reflector(settings, chat.archive, store, model, model)


async def test_remember_and_help_are_program_receipts(setup):
    _, store, chat, model, now = setup
    assert await send(setup, "／记住 新称呼和小雨一起种薄荷", "remember") == "已记住：新称呼 提到新称呼和小雨一起种薄荷。"
    saved, = store.search_keywords("种薄荷", card_id=chat.card_id)
    assert saved[0] == Memory(
        "{{user}} 提到{{user}}和{{char}}一起种薄荷。", "update", now,
        source_msg_ids=("remember",), importance=1, id=saved[0].id, source_at=now, scope_card_id=chat.card_id,
    )
    assert await send(setup, "/记住 备用原文", "fallback") == "已记住：备用原文"
    fallback, = store.search_keywords("备用原文")
    assert fallback[0].type == "fact"
    help_text = await send(setup, "/帮助", "help")
    assert [line.split()[0] for line in help_text.splitlines()] == [
        "/记住", "/忘掉", "/删除", "/恢复", "/不对", "/你怎么看我", "/回滚", "/切换", "/角色", "/未完", "/放下", "/帮助",
    ]
    assert len(model.rewrites) == 2 and not model.dialogues
    assert chat.archive.recent_turns(chat.owner_id, 10) == []
    for key, text in enumerate(("/未知指令", "/记住所有", " /帮助")):
        assert await send(setup, text, f"ordinary-{key}") == f"假回复：{text}"


async def test_remember_quote_uses_original_not_model_and_never_replays_a_prefix(setup, monkeypatch):
    _, store, chat, _, _ = setup

    async def paraphrase(*args, **kwargs):
        return {"type": "quote", "text": "我同意搬家。", "scene": "和小雨聊搬家"}

    monkeypatch.setattr(commands, "complete_object", paraphrase)
    text = "我同意搬家。说错了，还得再考虑。"
    assert await send(setup, "/记住 " + text) == "已记住：" + text
    memory = store.get(1)
    assert (memory.text, memory.type, memory.scope_card_id) == (text, "quote", chat.card_id)
    assert memory.scene == "和{{char}}聊搬家"
    context, snippets = chat.prompt.prepare_memories([memory])
    assert text in context and "新称呼" in context and len(snippets) == 1
    assert chat.prompt.prepare_memories([memory], total_budget=len(context) - 1) == ("", [])


@pytest.mark.parametrize(("answer", "selected"), [
    ("２", 1), ("确认", 0), ("是", 0), ("好", 0), ("取消", None), ("不", None),
    ("过期", None), ("闲聊打断", None),
])
async def test_confirmation_uses_only_the_next_message(setup, monkeypatch, answer, selected):
    _, store, _, model, now = setup
    ids = [
        store.insert(Memory(f"{{{{user}}}} 订了白茶{label}", "fact", now, state="dormant"), (1, 0))
        for label in ("甲", "乙")
    ]
    clock = [100.0]
    monkeypatch.setattr(commands, "monotonic", lambda: clock[0])
    receipt = await send(setup, "/忘掉 白茶")
    assert "1. 新称呼 订了白茶甲" in receipt and "2. 新称呼 订了白茶乙" in receipt
    if answer == "过期":
        clock[0] += 600
        assert await send(setup, "确认") == "假回复：确认"
    elif answer == "闲聊打断":
        assert await send(setup, "下雨了") == "假回复：下雨了"
        assert await send(setup, "确认") == "假回复：确认"
    elif selected is None:
        assert await send(setup, answer) == "已取消。"
    else:
        assert (await send(setup, answer)).startswith("已忘掉这条记忆。")
    assert [store.get(key).state for key in ids] == [
        "tombstone" if index == selected else "dormant" for index in range(2)
    ]
    if answer in ("取消", "不"):
        assert not model.dialogues


@pytest.mark.parametrize("answer", ["好", "１", "取消"])
async def test_confirmation_rejects_same_channel_messages_before_preview(setup, monkeypatch, answer):
    _, store, chat, _, now = setup
    key = store.insert(Memory("合成纸船书签", "fact", now), (1, 0))
    preview_at = now + 5
    monkeypatch.setattr(conversation, "time", lambda: preview_at)
    assert "请选择" in await chat.respond(message(setup, "/删除 纸船书签", "preview"))
    assert await chat.respond(message(setup, answer, "stale", timestamp=preview_at - 1)) == f"假回复：{answer}"
    assert store.get(key).state == "active"
    assert (await chat.respond(message(setup, "好", "fresh", timestamp=preview_at))).startswith("已移入回收站")
    assert store.get(key).state == "trash"


def seed_cleanup(setup):
    settings, store, chat, _, _ = setup
    data = settings.data_dir
    source = int(datetime(2026, 11, 27, 2, 15, tzinfo=settings.reflection.zone).timestamp())
    chat.archive.append(message(setup, f"合成出处 {FORGOTTEN}", "source", timestamp=source))
    key = store.insert(Memory(
        f"{{{{user}}}} 做了{FORGOTTEN}", "fact", source, source_msg_ids=("source",), source_at=source,
    ), (1, 0))
    updates = {}
    for card_id in ("rain", "mist"):
        root = f"memory/{card_id}"
        for name in ("bond.md", f"diary/{SOURCE_DAY}.md", f"diary/{diary_week(SOURCE_DAY)}"):
            updates[f"{root}/{name}"] = ("" if name == "bond.md" else None, f"我记得{FORGOTTEN}。{KEEP}\n")
        updates[f"{root}/thoughts.json"] = ("[]\n", json.dumps([
            f"想起{FORGOTTEN}。{KEEP}", "明天见。",
        ], ensure_ascii=False) + "\n")
        updates[f"{root}/self.md"] = ("", f"自我认识里有{FORGOTTEN}。")
    commit_reflection(data, updates, "chore: store synthetic cleanup fixture")
    return key, {name for name in updates if not name.endswith("/self.md")}


async def test_forget_cleans_all_cards_and_keeps_unrelated_sentences(setup):
    settings, store, chat, model, _ = setup
    key, paths = seed_cleanup(setup)
    data = settings.data_dir
    assert f"1. 新称呼 做了{FORGOTTEN}" in await send(setup, f"/忘掉 {FORGOTTEN}")
    assert await send(setup, "1") == "已忘掉这条记忆。"
    assert store.get(key).state == "tombstone"
    assert await chat.retriever.retrieve(FORGOTTEN) == []
    assert store.search((1, 0), state=None) == []
    assert store.pending_cleanups() == []
    assert len(model.cleanup) == 2
    assert set(git(data, "diff", "--name-only", "HEAD^", "HEAD").splitlines()) == paths
    assert "Memory-Cleanup:" in git(data, "log", "-1", "--format=%B")
    for name in paths:
        body = (data / name).read_text()
        if name.endswith("/thoughts.json"):
            assert json.loads(body) == [KEEP, "明天见。"]
        else:
            assert body == KEEP + "\n"


@pytest.mark.parametrize("failure", ["model", "commit"])
async def test_cleanup_failure_blocks_dates_and_retries_at_night(setup, failure, caplog):
    settings, store, _, model, _ = setup
    data = settings.data_dir
    key, paths = seed_cleanup(setup)
    before = git(data, "rev-parse", "HEAD")
    reject = data / ".git/hooks/commit-msg"
    if failure == "model":
        model.fail_cleanup = True
    else:
        reject.write_text("#!/bin/sh\nexit 1\n")
        reject.chmod(0o755)
    await send(setup, f"/忘掉 {FORGOTTEN}")
    assert await send(setup, "确认") == "已忘掉这条记忆。相关文件将在夜间重试清理。"
    assert "记忆文件清理待重试" in caplog.text
    assert store.get(key).state == "tombstone"
    assert store.pending_cleanup_days() == {SOURCE_DAY.isoformat()}
    assert git(data, "rev-parse", "HEAD") == before
    assert all(FORGOTTEN in (data / path).read_text() for path in paths)
    await send(setup, "普通对话里也不应读到待清理资料", "ordinary")
    assert not any("我和 新称呼 之间" in item["content"] for item in model.dialogues[-1])
    assert not any("想对 新称呼 说的话" in item["content"] for item in model.dialogues[-1])
    await send(setup, "11/26 和 11/27 那两天呢？", "date")
    assert not any("日记资料" in prompt["content"] for prompt in model.dialogues[-1])

    model.fail_cleanup = False
    reject.unlink(missing_ok=True)
    assert await reflector(setup).run_day(date(2026, 11, 30)) == "completed"
    assert store.pending_cleanups() == []
    assert set(git(data, "diff", "--name-only", "HEAD^", "HEAD").splitlines()) == paths
    assert all(FORGOTTEN not in (data / path).read_text() for path in paths)


async def test_forgotten_turn_stays_in_raw_archive_but_out_of_automatic_context(setup):
    settings, store, chat, model, now = setup
    day = datetime.fromtimestamp(now, settings.reflection.zone).date()
    await chat.respond_batch((message(setup, "合成批次开头", "batch-first"), message(setup, FORGOTTEN, "source")))
    source = store.insert(Memory(FORGOTTEN, "fact", now, source_at=now, source_msg_ids=("source",)), (1, 0))
    await send(setup, f"/忘掉 {FORGOTTEN}", "forget-today")
    assert await send(setup, "确认", "confirm-today") == "已忘掉这条记忆。"
    assert store.pending_cleanup_days() == {day.isoformat()}
    await send(setup, "无关的普通对话", "after")
    assert all(FORGOTTEN not in item["content"] for item in model.dialogues[-1])
    assert all("合成批次开头" not in item["content"] for item in model.dialogues[-1])

    archive_before = list(chat.archive.pending_records({}))
    closed = datetime.fromtimestamp(now + DAY_SECONDS, settings.reflection.zone)
    assert await reflector(setup).run_day(day, now=closed) == "completed"
    assert store.get(source).state == "tombstone"
    assert store.pending_cleanups() == []
    assert [item["text"] for item in model.reflections[-1]["messages"]] == [
        "无关的普通对话", "假回复：无关的普通对话",
    ]
    assert list(chat.archive.pending_records({})) == archive_before
    assert len([row for _, _, row in archive_before if FORGOTTEN in row.text and row.command is None]) == 2

    restarted = load_conversation(settings, fake=True)
    await restarted.respond(message(setup, "重启后", "after-restart"))
    assert [item["content"] for item in model.dialogues[-1] if item["role"] == "user"][-2:] == [
        "无关的普通对话", "重启后",
    ]
    assert all(FORGOTTEN not in item["content"] for item in model.dialogues[-1])

    extracted = []

    class ExtractionModel:
        async def complete(self, messages, *, json_mode=False):
            extracted.extend(json.loads(messages[-1]["content"])["messages"])
            return '{"memories":[]}'

    extractor = Extractor(chat.archive, store, chat.owner_id, settings.extraction, ExtractionModel(), chat._commands.embedder)
    assert await extractor.run_pending(force=True, now=now) == 0
    assert [item["text"] for item in extracted] == [
        "无关的普通对话", "假回复：无关的普通对话", "重启后", "假回复：重启后",
    ]


async def test_failed_cleanup_keeps_pending_card_files_out_of_reflection(setup):
    settings, store, _, model, now = setup
    day = datetime.fromtimestamp(now, settings.reflection.zone).date()
    seed_cleanup(setup)
    model.fail_cleanup = True
    await send(setup, f"/忘掉 {FORGOTTEN}", "forget-old")
    await send(setup, "确认", "confirm-old")
    await send(setup, "当晚的合成对话", "night")
    closed = datetime.fromtimestamp(now + DAY_SECONDS, settings.reflection.zone)
    assert await reflector(setup).run_day(day, now=closed) == "completed"
    assert store.pending_cleanup_days() == {SOURCE_DAY.isoformat()}
    payload, = model.reflections
    assert payload["bond"] == payload["previous_diary"] == ""
    directory = settings.data_dir / "memory/rain"
    assert FORGOTTEN in (directory / "bond.md").read_text()
    assert FORGOTTEN in (directory / "thoughts.json").read_text()
    assert FORGOTTEN not in (directory / f"diary/{day}.md").read_text()


async def test_trash_restore_and_expiry_remove_vector_and_index(setup, monkeypatch):
    settings, store, chat, _, now = setup
    key = store.insert(Memory(
        "月光书签", "fact", now, source_at=now - 4 * DAY_SECONDS, source_msg_ids=("synthetic-source",),
    ), (1, 0))
    unrelated = store.insert(Memory("普通石头", "fact", now), (0, 1))
    assert "1. 月光书签" in await send(setup, "/删除 月光书签")
    assert await send(setup, "好") == "已移入回收站。"
    assert store.get(key).state == "trash"
    assert await chat.retriever.retrieve_ranked("月光书签") == []
    assert "1. 月光书签" in await send(setup, "/恢复 月光书签")
    assert await send(setup, "1") == "已恢复记忆。"
    assert store.get(key).state == "active"
    assert store.suppressed_source_ids() == {"synthetic-source"}
    assert [item.id for item in await chat.retriever.retrieve_ranked("月光书签")] == [key]

    deleted = now + DAY_SECONDS
    monkeypatch.setattr(commands, "time", lambda: deleted)
    await send(setup, "/删除 月光书签")
    await send(setup, "确认")
    night = reflector(setup)
    boundary = deleted + 30 * DAY_SECONDS
    at = lambda ts: datetime.fromtimestamp(ts, settings.reflection.zone)
    assert await night.run_day(date(2026, 12, 31), now=at(boundary)) == "completed"
    assert store.get(key).state == "trash" and store.embeddings([key]) == {key: (1.0, 0.0)}
    assert await night.run_day(date(2027, 1, 1), now=at(boundary + 1)) == "completed"
    assert store.get(key) is None and store.embeddings([key]) == {}
    assert store.suppressed_source_ids() == {"synthetic-source"}
    assert store.search((1, 0), state="trash") == []
    assert store.get(unrelated) is not None
    with closing(sqlite3.connect(store.path)) as db:
        assert not db.execute("SELECT 1 FROM memory_keywords WHERE rowid = ?", (key,)).fetchone()


async def test_correction_links_replacement_and_closes_conflict(setup):
    _, store, _, _, now = setup
    old = store.insert(Memory("青茶", "fact", now - 1), (1, 0))
    conflicting = store.insert(Memory("橙汁", "fact", now - 1), (0, 1))
    store.finish_reflection("2026-11-25", MergePlan(now - 1, 0, [(old, conflicting, "conflict")]))
    assert store.pending_conflicts(after=0)
    assert "1. 青茶" in await send(setup, "/不对 青茶改成红茶", "correction")
    assert await send(setup, "是", "confirm") == "已纠正：新称呼 提到青茶改成红茶。"
    previous = store.get(old)
    [(new, _)] = store.search_keywords("红茶")
    assert (previous.state, previous.invalid_at) == ("superseded", now)
    assert new.linked_ids == (old,) and new.source_msg_ids == ("correction",)
    assert new.state == "active" and new.importance == new.confidence == 1
    assert not store.pending_conflicts(after=0)
    with closing(sqlite3.connect(store.path)) as db:
        assert db.execute("SELECT closed_at, corrected_by FROM memory_conflicts").fetchone() == (now, new.id)


async def test_rollback_uses_most_recent_reflection_of_current_card(setup):
    settings, _, _, _, _ = setup
    data = settings.data_dir
    assert "没有可回滚" in await send(setup, "/回滚")
    before = {
        "memory/rain/self.md": "旧自我认识\r\n",
        "memory/rain/bond.md": "旧关系\n",
        "memory/mist/bond.md": "另一张卡原关系\n",
    }
    commit_reflection(data, {path: ("", text) for path, text in before.items()}, "chore: initial state")
    commit_reflection(data, {
        path: (text, "反思后的内容\n") for path, text in before.items() if path.startswith("memory/rain/")
    }, "fix: card reflection\n\nReflection-Date: 2026-11-27")
    commit_reflection(data, {
        "memory/rain/diary/2026-11-28.md": (None, "该卡随后只写了日记。"),
        "memory/mist/bond.md": (before["memory/mist/bond.md"], "另一张卡的新关系"),
    }, "fix: later reflection\n\nReflection-Date: 2026-11-28")
    assert await send(setup, "/回滚") == "已回滚当前卡的自我认识和关系。"
    for path, old in before.items():
        expected = old if path.startswith("memory/rain/") else "另一张卡的新关系"
        assert (data / path).read_bytes() == expected.encode()
    assert git(data, "diff", "--name-only", "HEAD^", "HEAD").splitlines() == [
        "memory/rain/bond.md", "memory/rain/self.md",
    ]
    assert (data / "memory/rain/diary/2026-11-28.md").read_text() == "该卡随后只写了日记。"
    assert "没有可回滚" in await send(setup, "/回滚")


@pytest.mark.parametrize("cleanup", ["committed", "pending", "no-file-change"])
async def test_rollback_never_restores_pre_cleanup_bond(setup, cleanup):
    settings, store, chat, model, now = setup
    data = settings.data_dir
    path = "memory/rain/bond.md"
    old = f"我记得{FORGOTTEN}。{KEEP}"
    reflected = KEEP if cleanup == "no-file-change" else old + " 今天聊了折纸。"
    commit_reflection(data, {path: ("", old)}, "chore: old synthetic bond")
    commit_reflection(data, {path: (old, reflected)}, "fix: synthetic reflection\n\nReflection-Date: 2026-11-27")
    memory = store.insert(Memory(FORGOTTEN, "fact", now - 4 * DAY_SECONDS), (1, 0))
    model.fail_cleanup = cleanup == "pending"
    before_cleanup = git(data, "rev-parse", "HEAD")
    if cleanup == "no-file-change":
        await send(setup, f"/删除 {FORGOTTEN}", "delete")
        assert await send(setup, "确认", "confirm") == "已移入回收站。"
        assert store.purge_trash(now + 31 * DAY_SECONDS) == 1
        assert store.get(memory) is None
    else:
        await send(setup, f"/忘掉 {FORGOTTEN}", "forget")
        assert (await send(setup, "确认", "confirm")).startswith("已忘掉")
        assert store.get(memory).state == "tombstone"
    assert bool(store.pending_cleanup_days()) == (cleanup == "pending")
    head = git(data, "rev-parse", "HEAD")
    assert (head != before_cleanup) == (cleanup == "committed")
    before = (data / path).read_bytes()
    assert "无法确认旧反思版本可安全恢复" in await send(setup, "/回滚", "rollback")
    assert git(data, "rev-parse", "HEAD") == head and (data / path).read_bytes() == before
    assert [row.command for _, _, row in chat.archive.pending_records({})][-2:] == ["receipt", "receipt"]
    await send(setup, "合成下一轮", "after")
    assert all(FORGOTTEN not in item["content"] for item in model.dialogues[-1])


@pytest.mark.parametrize("replace_old_self", [False, True])
async def test_rollback_checks_new_reflection_for_carried_forward_old_self(setup, monkeypatch, replace_old_self):
    settings, store, _, model, now = setup
    key, _ = seed_cleanup(setup)
    await send(setup, f"/忘掉 {FORGOTTEN}", "forget")
    await send(setup, "确认", "confirm")
    assert store.get(key).state == "tombstone" and not store.pending_cleanup_days()
    path = settings.data_dir / "memory/rain/bond.md"
    before = path.read_bytes()
    complete = model.complete

    async def change_bond(messages, *, json_mode=False):
        response = await complete(messages, json_mode=json_mode)
        if messages[0]["content"] == REFLECT_PROMPT:
            output = json.loads(response) | {"bond": "新的合成关系。"}
            if replace_old_self:
                output["self"] = "新的合成自我认识。"
            return json.dumps(output)
        return response

    monkeypatch.setattr(model, "complete", change_bond)
    await send(setup, "合成夜间消息", "night")
    day = datetime.fromtimestamp(now, settings.reflection.zone).date()
    closed = datetime.fromtimestamp(now + DAY_SECONDS, settings.reflection.zone)
    assert await reflector(setup).run_day(day, now=closed) == "completed"
    assert path.read_text() == "新的合成关系。"
    receipt = await send(setup, "/回滚", "rollback")
    if replace_old_self:
        assert "无法确认旧反思版本可安全恢复" in receipt
        assert path.read_text() == "新的合成关系。"
        assert (path.parent / "self.md").read_text() == "新的合成自我认识。"
    else:
        assert receipt == "已回滚当前卡的自我认识和关系。"
        assert path.read_bytes() == before and FORGOTTEN.encode() not in before


@pytest.mark.parametrize(("fail_cleanup", "same_day"), [(False, False), (True, False), (False, True)])
async def test_failed_reflection_commit_still_attempts_both_maintenance_steps(setup, fail_cleanup, same_day, caplog):
    settings, store, _, model, now = setup
    data = settings.data_dir
    key, paths = seed_cleanup(setup)
    old = store.insert(Memory("合成过期回收", "fact", now - 32 * DAY_SECONDS), (1, 0))
    trash_at = now - 31 * DAY_SECONDS
    store.remove_memory(old, "trash", trash_at, [SOURCE_DAY.isoformat()])
    day = datetime.fromtimestamp(now, settings.reflection.zone).date()
    days = [SOURCE_DAY.isoformat(), day.isoformat()] if same_day else [SOURCE_DAY.isoformat()]
    store.remove_memory(key, "tombstone", now, days)
    model.fail_cleanup = fail_cleanup
    # Reject only the night's commit so a working cleanup can still commit its own files.
    hook = data / ".git/hooks/commit-msg"
    hook.write_text("#!/bin/sh\n! grep -q '^Reflection-Date:' \"$1\"\n")
    hook.chmod(0o755)
    await send(setup, "合成夜间消息", "night")
    closed = datetime.fromtimestamp(now + DAY_SECONDS, settings.reflection.zone)
    job = reflector(setup)
    assert await job.run_day(day, now=closed) == "failed"
    assert "数据仓库提交失败" in caplog.text and model.cleanup
    assert store.reflection_run(day.isoformat()) == (False, None)
    assert not (data / f"memory/rain/diary/{day}.md").exists()
    assert store.get(old) is None and store.get(key).state == "tombstone"
    assert store.pending_cleanup_days() == (set(days) if fail_cleanup or same_day else set())
    assert all((FORGOTTEN in (data / path).read_text()) == fail_cleanup for path in paths)
    if fail_cleanup:
        assert "记忆文件清理待重试" in caplog.text
    hook.unlink()
    model.fail_cleanup = False
    assert await job.run_day(day, now=closed) == "completed"
    assert not store.pending_cleanup_days()


@pytest.mark.parametrize("failure", ["cleanup_queue", "trash_purge"])
async def test_maintenance_failure_leaves_a_retry_on_completed_day(setup, failure, monkeypatch, caplog):
    settings, store, _, _, now = setup
    key, _ = seed_cleanup(setup)
    store.remove_memory(key, "trash", now - 31 * DAY_SECONDS, [SOURCE_DAY.isoformat()])
    job = reflector(setup)
    at = datetime.fromtimestamp(now, settings.reflection.zone)
    day = date(2026, 11, 30)

    def unavailable(*args):
        raise RuntimeError("synthetic maintenance failure")

    target = "pending_cleanups" if failure == "cleanup_queue" else "purge_trash"
    with monkeypatch.context() as patch:
        patch.setattr(store, target, unavailable)
        assert await job.run_day(day, now=at) == "failed"
    assert store.reflection_run(day.isoformat()) == (True, None)
    if failure == "cleanup_queue":
        assert "夜间记忆清理未完成" in caplog.text
        assert store.pending_cleanup_days() and store.get(key) is None
    else:
        assert "夜间回收站维护未完成" in caplog.text
        assert not store.pending_cleanup_days() and store.get(key).state == "trash"
    assert await job.run_day(day, now=at) == "skipped"
    assert not store.pending_cleanup_days() and store.get(key) is None


async def test_switch_accepts_id_exact_and_unique_partial_names(setup):
    settings, _, chat, model, _ = setup
    data = settings.data_dir
    assert (await send(setup, "/角色")).splitlines() == ["mist · 小雨二号 · 未启用", "rain · 小雨 · 启用"]
    await send(setup, "小雨的第一轮", "rain-first")
    assert (await send(setup, "/切换 mist")).startswith("已切换到")
    assert read_active_card_id(data) == chat.card_id == "mist"
    await send(setup, "二号的第一轮", "mist-first")
    assert all("小雨的第一轮" not in item["content"] for item in model.dialogues[-1])
    assert (await send(setup, "/切换 小雨")).startswith("已切换到 小雨（rain）")
    await send(setup, "小雨的第二轮", "rain-second")
    assert any(item["content"] == "小雨的第一轮" for item in model.dialogues[-1])
    assert (await send(setup, "/切换 二号")).startswith("已切换到 小雨二号")
    candidates = await send(setup, "/切换 雨")
    assert "匹配到多张卡" in candidates and "rain · 小雨" in candidates and "mist · 小雨二号" in candidates
    assert read_active_card_id(data) == "mist"


async def test_view_uses_important_memories_and_archive_flags_keep_only_dialogue_in_history(setup):
    settings, store, chat, model, now = setup
    data = settings.data_dir
    (data / "memory/rain/bond.md").write_text("{{char}} 与 {{user}} 一起看云。")
    (data / "memory/rain/thoughts.json").write_text('["想给 {{user}} 看云"]')
    for index in range(10):
        store.insert(Memory(f"重要条目{index} " + "纸" * 1000, "fact", now, importance=index / 10), (1, 0))
    for state in ("trash", "tombstone", "superseded", "dormant"):
        store.insert(Memory(f"仅供测试的失效条目 {state}", "fact", now, state=state, importance=1), (1, 0))
    await send(setup, "前一轮", "before")
    await send(setup, "/帮助", "help")
    view = "／你怎么看我  "
    assert await send(setup, view, "view") == f"假回复：{view}"
    prompt = model.dialogues[-1]
    assert {"role": "system", "content": "我和 新称呼 之间\n小雨 与 新称呼 一起看云。"} in prompt
    assert {"role": "system", "content": "想对 新称呼 说的话\n- 想给 新称呼 看云"} in prompt
    assert prompt[-1] == {"role": "user", "content": view}
    block = next(item["content"] for item in prompt if item["content"].startswith("背景资料"))
    assert len(block) == 6000 and block.index("重要条目9") < block.index("重要条目8")
    assert "重要条目0" not in block and "失效条目" not in block
    await send(setup, "后一轮", "after")
    assert any(item["content"] == view for item in model.dialogues[-1])
    assert all("/帮助" not in item["content"] for item in model.dialogues[-1])
    rows = [row for _, _, row in chat.archive.pending_records({})]
    assert [row.command for row in rows] == [None, None, "receipt", "receipt", "dialogue", "dialogue", None, None]
    restored = load_conversation(settings, fake=True)
    assert [(user.text, reply.text) for user, reply in restored.archive.recent_turns(restored.owner_id, 10)] == [
        (text, f"假回复：{text}") for text in ("前一轮", view, "后一轮")
    ]

    calls = []
    class ExtractionModel:
        async def complete(self, messages, *, json_mode=False):
            calls.extend(json.loads(messages[-1]["content"])["messages"])
            return '{"memories":[]}'

    extractor = Extractor(
        DailyArchive(data, settings.archive_timezone), store, settings.owner_id, settings.extraction,
        ExtractionModel(), chat._commands.embedder,
    )
    assert await extractor.run_pending(force=True, now=now) == 0
    assert [item["text"] for item in calls] == ["前一轮", "假回复：前一轮", "后一轮", "假回复：后一轮"]
    assert list(chat.archive.pending_records(store.extraction_offsets())) == []


async def test_failed_receipt_delivery_does_not_leave_a_pending_confirmation(setup):
    _, store, chat, _, now = setup
    key = store.insert(Memory("合成枫叶手账", "fact", now), (1, 0))

    async def delivery_failed(text):
        assert text.startswith("请选择要忘掉的记忆。")
        raise OSError("synthetic delivery failure")

    with pytest.raises(OSError):
        await chat.respond(message(setup, "/忘掉 枫叶手账"), deliver=delivery_failed)
    assert await send(setup, "好", "after-failure") == "假回复：好"
    assert store.get(key).state == "active"


async def test_authorization_precedes_commands_and_confirmation(setup):
    _, store, chat, model, now = setup
    key = store.insert(Memory("石头书签", "fact", now), (1, 0))
    await send(setup, "/忘掉 石头书签")
    for text in ("/记住 合成文字", "/切换 mist", "确认"):
        assert await chat.respond(replace(message(setup, text), sender_id="999")) is None
    assert store.get(key).state == "active" and not model.rewrites and not model.dialogues
    assert list(chat.archive.pending_records({}))[0][2].text == "/忘掉 石头书签"
    assert len(list(chat.archive.pending_records({}))) == 2
    assert (await send(setup, "确认")).startswith("已忘掉")
