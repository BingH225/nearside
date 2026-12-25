import asyncio
import json
import sqlite3
import sys
from contextlib import closing, suppress
from dataclasses import asdict, replace
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import __main__ as cli
from app.config import DEFAULT_QQ_SYSTEM_TEXTS, EmbeddingSettings, ExtractionSettings
from app.core.archive import DailyArchive
from app.core.messages import Message
from app.inner.conversation import load_conversation
from app.llm.deepseek import FakeLLM, LLMError
from app.llm.embedding import EmbeddingError
from app.memory import extract, retrieve
from app.memory.data_repository import init_data_repository, switch_card, update_card
from app.memory.extract import Extractor, create_extractor, next_window
from app.memory.store import Memory, MemoryStore
from app.persona.card import Card
from app.persona.registry import card_id_for_name


class ExtractionLLM:
    def __init__(self, rows=()):
        self.rows = rows
        self.calls = []
        self.failure = False

    async def complete(self, messages, *, json_mode=False):
        assert json_mode
        assert "相对日期" in messages[0]["content"]
        self.calls.append(json.loads(messages[1]["content"]))
        if self.failure:
            raise LLMError("fake")
        return json.dumps({"memories": self.rows}, ensure_ascii=False)


class ExtractionEmbedder:
    def __init__(self):
        self.texts = []
        self.fail_text = None

    async def embed(self, text):
        self.texts.append(text)
        if text == self.fail_text:
            raise EmbeddingError("fake")
        return [1.0, 0.0]


@pytest.fixture
def archive(settings):
    return DailyArchive(settings.data_dir, settings.archive_timezone)


@pytest.fixture
def store(settings):
    return MemoryStore(settings.data_dir, EmbeddingSettings(dimensions=2))


def at(settings, value):
    return int(datetime.fromisoformat(value).replace(tzinfo=settings.archive_timezone).timestamp())


def owner_message(settings, timestamp, message_id, text="昨天喝了燕麦奶"):
    return Message("inner", "qq", "private", settings.owner_id, message_id, text, timestamp, False)


def add_turn(archive, settings, timestamp, index, text="昨天喝了燕麦奶"):
    owner = owner_message(settings, timestamp, f"user-{index}", text)
    reply = replace(owner, sender_id="bot", message_id=f"bot-{index}", text="哦，你换口味了？", ts=timestamp + 1, is_self=True)
    archive.append(owner)
    archive.append(reply)
    return owner, reply


def entry(**changes):
    return {
        "text": "{{user}} 于 2026-11-25 喝了燕麦奶。", "type": "event", "scene": None,
        "importance": 0.7, "confidence": 0.4, "valid_from": "2026-11-25",
        "linked_ids": [], "source_msg_ids": ["user-1"], **changes,
    }


async def test_extraction_waits_for_ten_replied_turns(settings, archive, store):
    start = at(settings, "2026-11-26T10:00")
    llm = ExtractionLLM([entry()])
    extractor = Extractor(archive, store, settings.owner_id, settings.extraction, llm, ExtractionEmbedder())
    for index in range(1, 10):
        add_turn(archive, settings, start + index * 10, index)
    archive.append(owner_message(settings, start + 100, "catchup-1"))
    archive.append(owner_message(settings, start + 101, "catchup-2"))
    assert await extractor.run_pending(now=start + 102) == 0
    assert not llm.calls and not store.extraction_offsets()
    owner, reply = add_turn(archive, settings, start + 103, 10)
    assert await extractor.run_pending(now=start + 105) == 1
    assert len(llm.calls) == 1
    assert len(llm.calls[0]["messages"]) == 22
    assert [item["message_id"] for item in llm.calls[0]["messages"][-2:]] == [owner.message_id, reply.message_id]
    assert store.get(1).source_at == start + 10


async def test_reflection_flushes_only_before_cutoff(settings, archive, store):
    cutoff = at(settings, "2026-11-27T03:30:00")
    owner, reply = add_turn(archive, settings, cutoff - 2, 1)
    later, later_reply = add_turn(archive, settings, cutoff, 2)
    llm = ExtractionLLM([entry()])
    extractor = Extractor(archive, store, settings.owner_id, settings.extraction, llm, ExtractionEmbedder())
    assert await extractor.run_pending(force=True, until=cutoff) == 1
    assert [row["message_id"] for row in llm.calls[0]["messages"]] == [owner.message_id, reply.message_id]
    assert await extractor.run_pending(force=True, until=cutoff) == 0
    llm.rows = [entry(source_msg_ids=[later.message_id])]
    assert await extractor.run_pending(force=True) == 1
    assert [row["message_id"] for row in llm.calls[1]["messages"]] == [later.message_id, later_reply.message_id]


async def test_extraction_skips_complete_bad_archive_lines(settings, archive, store, caplog):
    start = at(settings, "2026-11-26T10:00")
    owner = owner_message(settings, start, "user-1")
    archive.append(owner)
    path = archive.directory / "2026-11-26.jsonl"
    first_bad_offset = path.stat().st_size
    malformed = b"{unparseable-private-content\n"
    invalid_fields = json.dumps({**asdict(owner), "is_self": 0, "text": "invalid-private-content"})
    with path.open("ab") as file:
        file.write(malformed)
        file.write(invalid_fields.encode("utf-8") + b"\n")
    archive.append(replace(owner, sender_id="bot", message_id="bot-1", ts=start + 1, is_self=True))
    llm = ExtractionLLM([entry()])
    extractor = Extractor(archive, store, settings.owner_id, settings.extraction, llm, ExtractionEmbedder())

    assert await extractor.run_pending(force=True) == 1
    assert [row["message_id"] for row in llm.calls[0]["messages"]] == ["user-1", "bot-1"]
    assert store.extraction_offsets() == {path.name: path.stat().st_size}
    assert await extractor.run_pending(force=True) == 0
    assert [record.getMessage() for record in caplog.records if record.name == "app.core.archive"] == [
        f"跳过原始归档坏行（{path.name}，字节偏移 {offset}）"
        for offset in (first_bad_offset, first_bad_offset + len(malformed))
    ]


async def test_extraction_leaves_unfinished_archive_line_pending(settings, archive, store, caplog):
    start = at(settings, "2026-11-26T10:00")
    owner = owner_message(settings, start, "user-1")
    archive.append(owner)
    path = archive.directory / "2026-11-26.jsonl"
    with path.open("ab") as file:
        file.write(b"{bad line\n")
        complete_end = file.tell()
        file.write(json.dumps(asdict(replace(owner, message_id="user-2"))).encode("utf-8"))
    llm = ExtractionLLM()
    extractor = Extractor(archive, store, settings.owner_id, settings.extraction, llm, ExtractionEmbedder())

    assert await extractor.run_pending(force=True) == 0
    assert store.extraction_offsets() == {path.name: complete_end}
    assert [row["message_id"] for row in llm.calls[0]["messages"]] == ["user-1"]
    assert await extractor.run_pending(force=True) == 0
    assert store.extraction_offsets() == {path.name: complete_end}
    assert len(llm.calls) == 1
    assert caplog.text.count("跳过原始归档坏行") == 1

    with path.open("ab") as file:
        file.write(b"\n")
    assert await extractor.run_pending(force=True) == 0
    assert store.extraction_offsets() == {path.name: path.stat().st_size}
    assert [row["message_id"] for row in llm.calls[1]["messages"]] == ["user-2"]


@pytest.mark.parametrize("next_time", ["2026-11-26T20:00:01", "2026-11-27T00:00:00"])
def test_boundary_flushes_first_window_and_does_not_consume_next(settings, archive, next_time):
    second = at(settings, next_time)
    first = second - (180 * 60 + 1 if "20:00" in next_time else 60)
    first_turn = add_turn(archive, settings, first, 1)
    second_turn = add_turn(archive, settings, second, 2)
    config = ExtractionSettings()
    before = next_window(archive, {}, settings.owner_id, config, second + 2)
    assert before.messages == list(first_turn)
    assert next_window(archive, before.offsets, settings.owner_id, config, second + 2) is None
    after = next_window(archive, before.offsets, settings.owner_id, config, second + 2, force=True)
    assert after.messages == list(second_turn)


@pytest.mark.parametrize("first_time, elapsed", [("2026-11-26T10:00:00", 10800), ("2026-11-26T23:59:00", 59)])
def test_tail_flushes_at_idle_or_midnight_without_new_message(settings, archive, first_time, elapsed):
    first = at(settings, first_time)
    turn = add_turn(archive, settings, first, 1)
    config = ExtractionSettings()
    assert next_window(archive, {}, settings.owner_id, config, first + elapsed) is None
    window = next_window(archive, {}, settings.owner_id, config, first + elapsed + 1)
    assert window.messages == list(turn)


async def test_extract_stores_evidence_and_skips_invalid_entries(settings, archive, store, caplog):
    start = at(settings, "2026-11-26T10:00")
    archive.append(replace(owner_message(settings, start - 1, "unsolicited"), is_self=True))
    archive.append(replace(owner_message(settings, start - 1, "other"), sender_id="other"))
    add_turn(archive, settings, start, 1)
    old = Memory("小舟 早餐喝牛奶。", "fact", start)
    old_id = store.insert(old, (1, 0))
    hidden_id = store.insert(replace(old, confidence=0.1), (1, 0))
    llm = ExtractionLLM([
        entry(linked_ids=[hidden_id, True, old_id, "1", old_id]), entry(source_msg_ids=[]), entry(source_msg_ids=["missing"]),
        entry(source_msg_ids=["bot-1"]), entry(linked_ids="bad"), entry(importance=True),
        entry(valid_from="昨天"), entry(valid_from="2026-02-30"), entry(type="unknown"),
        entry(type="quote", scene="早餐", text="{{user}} 吃早餐时说过：‘燕麦奶真香。’", confidence=0.9),
        entry(type="quote", scene="早餐", text="昨天喝了燕麦奶", confidence=0.9),
    ])
    embedder = ExtractionEmbedder()
    extractor = Extractor(archive, store, settings.owner_id, settings.extraction, llm, embedder)

    assert await extractor.run_pending(force=True) == 3
    assert llm.calls[0]["related_memories"] == [{"id": old_id, "text": old.text, "type": "fact"}]
    assert [(row["speaker"], row["date"], row["message_id"]) for row in llm.calls[0]["messages"]] == [
        ("{{user}}", "2026-11-26", "user-1"), ("{{char}}", "2026-11-26", "bot-1"),
    ]
    memory = store.get(hidden_id + 1)
    assert memory.linked_ids == (old_id,)
    assert memory.source_msg_ids == ("user-1",)
    assert memory.valid_from == at(settings, "2026-11-25T00:00")
    assert memory.confidence == 0.4 and memory.state == "active"
    assert store.get(old_id) == replace(old, id=old_id)
    assert store.get(hidden_id + 2).linked_ids == ()
    assert store.get(hidden_id + 3).scene == "早餐"
    assert store.get(hidden_id + 3).text == "昨天喝了燕麦奶"
    assert len(embedder.texts) == 4
    assert caplog.text.count("跳过不合格记忆条目") == 8
    assert "真香" not in caplog.text
    assert await extractor.run_pending(force=True) == 0


async def test_quotes_reject_partial_turns_other_speakers_and_spliced_sources(settings, archive, store, caplog):
    start = at(settings, "2026-11-26T10:00")
    add_turn(archive, settings, start, 1, "听他们说，我爱爬山。其实不太喜欢。")
    add_turn(archive, settings, start + 2, 2, "我最近只练琴。")
    llm = ExtractionLLM([
        entry(type="quote", text="我爱爬山。", scene="爱好"),
        entry(type="quote", text="听他们说，我爱爬山。", scene="爱好"),
        entry(type="quote", text="哦，你换口味了？", scene="早餐"),
        entry(type="quote", text="我最近只练琴。", scene="爱好"),
        entry(type="quote", text="我最近只练琴。", scene="爱好", source_msg_ids=["user-1", "user-2"]),
        entry(type="quote", text="  我最近只练琴。", scene="和小雨练习", source_msg_ids=["user-2"]),
        entry(type="preference", text="{{user}} 不太喜欢爬山。"),
    ])
    embedder = ExtractionEmbedder()
    extractor = Extractor(archive, store, settings.owner_id, settings.extraction, llm, embedder, card_name="小雨")
    assert await extractor.run_pending(force=True) == 2
    memory = store.get(1)
    assert memory.text == "我最近只练琴。" and memory.scope_card_id == card_id_for_name("小雨")
    assert memory.source_at == start + 2 and memory.scene == "和{{char}}练习"
    assert embedder.texts[1:] == [memory.text, "{{user}} 不太喜欢爬山。"]
    assert "爬山" not in caplog.text and caplog.text.count("跳过不合格记忆条目") == 5


async def test_ambiguous_source_id_cannot_attest_a_quote(settings, archive, store):
    first = at(settings, "2026-11-26T10:00")
    add_turn(archive, settings, first, 1, "第一次")
    add_turn(archive, settings, first + 2, 1, "第二次")
    llm = ExtractionLLM([entry(type="quote", text="第二次", scene="测试")])
    extractor = Extractor(archive, store, settings.owner_id, settings.extraction, llm, ExtractionEmbedder())
    assert await extractor.run_pending(force=True) == 0


async def test_configured_names_are_replaced_before_embedding_and_storage(
    settings, card_document, archive, store, monkeypatch,
):
    settings = replace(settings, user_name="小雨同学", embedding=EmbeddingSettings(dimensions=2))
    settings.card.parent.mkdir()
    settings.card.write_text(json.dumps(card_document), encoding="utf-8")
    add_turn(archive, settings, at(settings, "2026-11-26T10:00"), 1,
             text="小雨同学对小雨说，小雨 可以记住 13800000000。")
    llm = ExtractionLLM([entry(
        type="quote", text="小雨同学对小雨说，{{char}} 可以记住 [手机号已打码]。",
        scene="小雨和小雨同学聊早餐",
    )])
    embedder = ExtractionEmbedder()
    monkeypatch.setenv("PA_LIVE_LLM", "1")
    monkeypatch.setenv("DEEPSEEK_INNER_API_KEY", "fixture-only")
    monkeypatch.setenv("SILICONFLOW_API_KEY", "fixture-only")
    monkeypatch.setattr(extract, "DeepSeek", lambda *args: llm)
    monkeypatch.setattr(extract, "SiliconFlow", lambda *args: embedder)

    extractor = create_extractor(settings)
    assert await extractor.run_pending(force=True) == 1
    assert [message["speaker"] for message in llm.calls[0]["messages"]] == ["{{user}}", "{{char}}"]
    assert "QQ 昵称" in extractor.prompt and "{{user}}" in extractor.prompt and "{{char}}" in extractor.prompt
    memory = store.get(1)
    assert memory.text == "{{user}}对{{char}}说，{{char}} 可以记住 [手机号已打码]。"
    assert memory.scene == "{{char}}和{{user}}聊早餐"
    assert memory.scope_card_id == card_id_for_name("小雨")
    assert embedder.texts[-1] == memory.text


async def test_extraction_normalizes_using_each_source_cards_name(settings, card_document, store, monkeypatch):
    settings = replace(settings, embedding=EmbeddingSettings(dimensions=2))
    data = settings.data_dir
    init_data_repository(data)
    card = data / "test-card.json"
    Card(card_document).export(card)
    update_card(data, card, "rain")
    card_document["data"]["name"] = "小岚"
    Card(card_document).export(card)
    update_card(data, card, "mist")
    switch_card(data, "mist")
    card_document["data"]["name"] = "新名字"
    Card(card_document).export(card)
    update_card(data, card, "rain")
    archive = DailyArchive(data, settings.archive_timezone)
    start = at(settings, "2026-11-26T10:00")
    for index, (card_id, historical_name) in enumerate((("rain", "小雨"), ("mist", None)), start=1):
        question = replace(
            owner_message(settings, start + 10 * index, f"user-{index}"),
            card_id=card_id, card_name=historical_name,
        )
        archive.append(question)
        archive.append(replace(question, is_self=True, sender_id="bot", message_id=f"bot-{index}"))
    llm = ExtractionLLM([
        entry(text="小舟 向小雨提及小岚茶馆。"),
        entry(text="小舟 向小岚分享小雨日记。", source_msg_ids=["user-2"]),
        entry(
            type="quote", text="小舟 和小雨、小岚都聊过茶。", scene="小雨和小岚",
            source_msg_ids=["user-1", "user-2"],
        ),
    ])
    embedder = ExtractionEmbedder()
    monkeypatch.setattr(extract, "load_environment", lambda _, *names: dict.fromkeys(names, "1"))
    monkeypatch.setattr(extract, "DeepSeek", lambda *args: llm)
    monkeypatch.setattr(extract, "SiliconFlow", lambda *args: embedder)

    extractor = create_extractor(settings)
    assert await extractor.run_pending(force=True) == 2
    assert [[message["message_id"] for message in call["messages"]] for call in llm.calls] == [
        ["user-1", "bot-1"], ["user-2", "bot-2"],
    ]
    assert [store.get(index).text for index in (1, 2)] == [
        "{{user}} 向{{char}}提及小岚茶馆。",
        "{{user}} 向{{char}}分享小雨日记。",
    ]
    assert [store.get(index).scope_card_id for index in (1, 2)] == ["rain", "mist"]
    assert embedder.texts[1::2] == [store.get(index).text for index in (1, 2)]


@pytest.mark.parametrize(("text", "kind", "private", "scope"), [
    ("{{char}} 答应帮 {{user}} 修木钟。", "plan", False, "a"),
    ("{{user}} 喜欢木钟。", "preference", False, None),
    ("{{user}} 收藏木钟。", "fact", True, "a"),
])
async def test_extracted_memory_visibility_after_switching_cards(
    settings, card_document, store, monkeypatch, text, kind, private, scope,
):
    settings = replace(settings, embedding=EmbeddingSettings(dimensions=2))
    init_data_repository(settings.data_dir)
    card = settings.data_dir / "synthetic-card.json"
    for card_id in ("a", "b"):
        card_document["data"]["name"] = f"合成卡 {card_id.upper()}"
        Card(card_document).export(card)
        update_card(settings.data_dir, card, card_id)
    chat = load_conversation(settings, fake=True, restore_history=False)
    assert chat.card_id == "a"
    start = at(settings, "2026-11-26T10:00")
    monkeypatch.setattr(retrieve, "time", lambda: start)
    owner = replace(owner_message(settings, start, "user-1", "木钟"), card_id=chat.card_id)
    chat.archive.append(owner)
    llm = ExtractionLLM([entry(text=text, type=kind, private_to_card=private, confidence=1)])
    embedder = ExtractionEmbedder()
    extractor = Extractor(chat.archive, store, settings.owner_id, settings.extraction, llm, embedder)
    assert await extractor.run_pending(force=True) == 1
    assert store.get(1).scope_card_id == scope

    async def visible():
        keyword = await chat.retriever.retrieve_ranked("木钟", card_id=chat.card_id, now=start)
        chat.retriever.embedder = embedder
        vector = await chat.retriever.retrieve_ranked("没有相同关键词", card_id=chat.card_id, now=start)
        chat.retriever.embedder = None
        assert [memory.id for memory in keyword] == [memory.id for memory in vector]
        _, snippets = await chat._prompt_background([owner], "木钟")
        assert [memory_id for memory_id, _ in snippets] == [memory.id for memory in keyword]
        return bool(keyword)

    assert await chat.switch_card("b")
    assert await visible() == (scope is None)
    llm.rows = []
    chat.archive.append(replace(owner, message_id="user-2", card_id=chat.card_id))
    assert await extractor.run_pending(force=True) == 0
    assert [row["id"] for row in llm.calls[-1]["related_memories"]] == ([1] if scope is None else [])
    assert await chat.switch_card("a")
    assert await visible()


@pytest.mark.parametrize("card_name, user_name", [("云", "山"), ("", " ")])
async def test_short_or_empty_names_do_not_replace_text(settings, archive, store, card_name, user_name):
    add_turn(archive, settings, at(settings, "2026-11-26T10:00"), 1)
    text = "{{user}}对{{char}}说山上有云。"
    extractor = Extractor(
        archive, store, settings.owner_id, settings.extraction,
        ExtractionLLM([entry(text=text)]), ExtractionEmbedder(), card_name=card_name, user_name=user_name,
    )

    assert await extractor.run_pending(force=True) == 1
    assert store.get(1).text == text


async def test_name_replacement_preserves_redaction(settings, archive, store):
    add_turn(archive, settings, at(settings, "2026-11-26T10:00"), 1)
    extractor = Extractor(
        archive, store, settings.owner_id, settings.extraction,
        ExtractionLLM([entry(text="138 提到手机号 13800138000。")]), ExtractionEmbedder(), user_name="138",
    )

    assert await extractor.run_pending(force=True) == 1
    assert store.get(1).text == "{{user}} 提到手机号 [手机号已打码]。"


@pytest.mark.parametrize("failure", ["llm", "embedding", "index"])
async def test_failed_window_retries_after_restart(settings, archive, store, failure):
    first = at(settings, "2026-11-25T20:00")
    add_turn(archive, settings, first, 0)
    llm = ExtractionLLM()
    embedder = ExtractionEmbedder()
    extractor = Extractor(archive, store, settings.owner_id, settings.extraction, llm, embedder)
    assert await extractor.run_pending(force=True) == 0
    previous = store.extraction_offsets()
    assert previous == {"2026-11-25.jsonl": (archive.directory / "2026-11-25.jsonl").stat().st_size}
    add_turn(archive, settings, first + 86400, 1)
    llm.rows = [entry(), entry(text="{{user}} 换了早餐饮料。")]
    if failure == "llm":
        llm.failure = True
    elif failure == "embedding":
        embedder.fail_text = llm.rows[-1]["text"]
    else:
        with closing(sqlite3.connect(store.path)) as db, db:
            db.execute("DROP TABLE memory_keywords")

    with pytest.raises((LLMError, EmbeddingError, sqlite3.Error)):
        await extractor.run_pending(force=True)
    assert store.extraction_offsets() == previous
    assert store.search((1, 0)) == []

    restarted_store = MemoryStore(settings.data_dir, EmbeddingSettings(dimensions=2))
    restarted_llm = ExtractionLLM(llm.rows)
    restarted = Extractor(archive, restarted_store, settings.owner_id, settings.extraction, restarted_llm, ExtractionEmbedder())
    assert await restarted.run_pending(force=True) == 2
    assert [row["message_id"] for row in restarted_llm.calls[0]["messages"]] == ["user-1", "bot-1"]
    assert await restarted.run_pending(force=True) == 0
    assert len(restarted_llm.calls) == 1
    add_turn(archive, settings, first + 60, 2)
    restarted_llm.rows = [entry(source_msg_ids=["user-2"])]
    assert await restarted.run_pending(force=True) == 1
    assert [row["message_id"] for row in restarted_llm.calls[-1]["messages"]] == ["user-2", "bot-2"]


@pytest.mark.parametrize("condition", ["fake", "opt-in", "deepseek", "siliconflow", "db"])
async def test_serve_without_extraction_still_replies(settings, card_document, monkeypatch, caplog, condition):
    monkeypatch.setenv("PA_LIVE_LLM", "0" if condition == "opt-in" else "1")
    monkeypatch.setenv("DEEPSEEK_INNER_API_KEY", "" if condition == "deepseek" else "fixture-only")
    monkeypatch.setenv("SILICONFLOW_API_KEY", "" if condition == "siliconflow" else "fixture-only")
    settings.card.parent.mkdir()
    settings.card.write_text(json.dumps(card_document), encoding="utf-8")

    class Adapter:
        conversation = load_conversation(settings, fake=True)

        async def run(self):
            reply = await self.conversation.respond(owner_message(settings, 1, "test", "你好"))
            assert reply == "假回复：你好"

    with caplog.at_level("INFO"):
        adapter = Adapter()
        await cli.serve(settings, adapter.conversation, adapter=adapter, fake=condition == "fake")
    assert caplog.text.count("批量抽取未启用") == 1
    assert not (settings.data_dir / "db").exists()


async def test_background_extraction_failure_does_not_stop_chat(settings, card_document, archive, store, monkeypatch, caplog):
    settings.card.parent.mkdir()
    settings.card.write_text(json.dumps(card_document), encoding="utf-8")
    started = asyncio.Event()

    class FailingLLM(ExtractionLLM):
        async def complete(self, messages, *, json_mode=False):
            started.set()
            raise LLMError("fake")

    add_turn(archive, settings, at(settings, "2026-11-26T10:00"), 1)
    extractor = Extractor(
        archive, store, settings.owner_id, ExtractionSettings(turns=1), FailingLLM(), ExtractionEmbedder(),
    )
    def create_worker(settings, *, fake, card):
        assert card is adapter.conversation.prompt.card
        return extractor

    monkeypatch.setattr(cli, "create_extractor", create_worker)
    async def no_reflection(*args):
        pass

    monkeypatch.setattr(cli, "run_reflection_schedule", no_reflection)

    class Adapter:
        conversation = load_conversation(settings, fake=True)

        async def run(self):
            await asyncio.wait_for(started.wait(), 3)
            memory = self.conversation.memory
            assert memory.control.extractor is extractor
            assert memory.control.locator is memory.judge is self.conversation.judge
            assert await self.conversation.respond(owner_message(settings, 1, "test", "你好")) == "假回复：你好"

    adapter = Adapter()
    await cli.serve(settings, adapter.conversation, adapter=adapter, fake=False)
    assert not store.extraction_offsets()
    assert "未完成的窗口将在 60 秒后重试" in caplog.text


@pytest.mark.parametrize("inserted", [0, 1])
async def test_background_extraction_backs_off_until_success(settings, archive, store, monkeypatch, caplog, inserted):
    extractor = Extractor(archive, store, settings.owner_id, settings.extraction, ExtractionLLM(), ExtractionEmbedder())
    run_pending = AsyncMock(side_effect=[LLMError("fake")] * 8 + [inserted, LLMError("fake")])
    monkeypatch.setattr(extractor, "run_pending", run_pending)
    delays = []

    async def sleep(seconds):
        delays.append(seconds)
        if len(delays) == 10:
            raise asyncio.CancelledError

    monkeypatch.setattr(extract, "asyncio", SimpleNamespace(sleep=sleep))
    with pytest.raises(asyncio.CancelledError):
        await extractor.run()

    failures = [60, 120, 240, 480, 960, 1920, 3600, 3600]
    assert delays == [*failures, 15, 60]
    assert [record.getMessage() for record in caplog.records if record.name == "app.memory.extract"] == [
        f"批量抽取失败，未完成的窗口将在 {seconds} 秒后重试（LLMError）"
        for seconds in [*failures, 60]
    ]


async def test_long_extraction_failure_alerts_and_recovers(settings, archive, store, monkeypatch, running_alerts):
    llm = ExtractionLLM()
    llm.failure = True
    timestamp = at(settings, "2026-11-26T10:00")
    add_turn(archive, settings, timestamp, 1)
    extractor = Extractor(
        archive, store, settings.owner_id, ExtractionSettings(turns=1), llm, ExtractionEmbedder(),
    )
    monkeypatch.setattr(extract, "RETRY_INITIAL_SECONDS", 0.02)
    monkeypatch.setattr(extract, "RETRY_MAX_SECONDS", 0.02)
    async with running_alerts(extraction_failure_hours=0.00005) as (alerts, messages):
        worker = asyncio.create_task(extractor.run(alerts=alerts))
        try:
            subject, _ = await messages.get()
            assert subject.endswith("批量抽取连续失败")
            assert len(llm.calls) >= 2
            llm.failure = False
            assert (await messages.get())[0].endswith("批量抽取连续失败已恢复")
            assert messages.empty()
        finally:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker
    assert store.extraction_offsets()


async def test_extraction_skips_legacy_qq_system_text(settings, archive, store):
    timestamp = at(settings, "2026-11-26T10:00")
    system_texts = DEFAULT_QQ_SYSTEM_TEXTS + ("自定义好友提示",)
    for index, text in enumerate(system_texts):
        archive.append(owner_message(settings, timestamp + index, f"system-{index}", text))
    archive.append(owner_message(settings, timestamp + 3, "prefix", "自定义好友提示后面有内容"))
    add_turn(archive, settings, timestamp + 4, 1)
    llm = ExtractionLLM()
    embedder = ExtractionEmbedder()
    extractor = Extractor(
        archive, store, settings.owner_id, ExtractionSettings(turns=1), llm, embedder,
        system_private_texts=system_texts,
    )
    assert await extractor.run_pending(force=True, now=timestamp + 10) == 0
    assert [row["message_id"] for row in llm.calls[0]["messages"]] == ["prefix", "user-1", "bot-1"]
    assert all(text not in embedder.texts[0] for text in DEFAULT_QQ_SYSTEM_TEXTS)
    assert await extractor.run_pending(force=True, now=timestamp + 10) == 0
    assert len(llm.calls) == 1


async def test_archive_redaction_does_not_change_live_prompt(settings, card_document, archive):
    settings.card.parent.mkdir()
    settings.card.write_text(json.dumps(card_document), encoding="utf-8")
    conversation = load_conversation(settings, fake=True)
    assert isinstance(conversation.llm, FakeLLM)
    text = (
        "手机号 13800138000，+86 139-0000-0000，身份证 11010519491231002X，"
        "银行卡 4111 1111 1111 1111，邮箱 ray.test+demo@example.com。"
        "QQ号：13800138000，另一个 QQ 123456789，3 点，2026-11-26，普通数字 1234567890123456。"
    )
    assert await conversation.respond(owner_message(settings, at(settings, "2026-11-26T10:00"), "redact", text)) == f"假回复：{text}"
    records = list(archive.pending_records({}))
    expected = (
        "手机号 [手机号已打码]，[手机号已打码]，身份证 [身份证号已打码]，"
        "银行卡 [银行卡号已打码]，邮箱 [邮箱已打码]。"
        "QQ号：13800138000，另一个 QQ 123456789，3 点，2026-11-26，普通数字 1234567890123456。"
    )
    assert records[0][2].text == expected
    assert records[1][2].text == f"假回复：{expected}"


def test_manual_command_can_run_without_persona(settings, archive, store, monkeypatch, capsys):
    add_turn(archive, settings, at(settings, "2026-11-26T10:00"), 1)
    extractor = Extractor(archive, store, settings.owner_id, settings.extraction, ExtractionLLM([entry()]), ExtractionEmbedder())
    monkeypatch.setattr(cli, "create_extractor", lambda configured: extractor)
    monkeypatch.setattr(sys, "argv", ["app", "memory-extract", "--data-dir", str(settings.data_dir)])
    cli.main()
    assert "写入 1 条记忆" in capsys.readouterr().out
    cli.main()
    assert "写入 0 条记忆" in capsys.readouterr().out


def test_extractor_uses_judge_model_by_default(settings, store, monkeypatch):
    monkeypatch.setenv("PA_LIVE_LLM", "1")
    monkeypatch.setenv("DEEPSEEK_INNER_API_KEY", "fixture-only")
    monkeypatch.setenv("SILICONFLOW_API_KEY", "fixture-only")
    settings = replace(settings, embedding=EmbeddingSettings(dimensions=2))
    assert create_extractor(settings).llm.model == settings.judge_model
    custom = replace(settings, extraction=ExtractionSettings(model="custom"))
    assert create_extractor(custom).llm.model == "custom"
