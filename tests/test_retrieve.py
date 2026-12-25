import asyncio
import json
import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest
import yaml

from app.config import DEFAULT_DECAY_DAYS, ContextQuerySettings, RetrievalSettings, load_settings
from app.inner import conversation
from app.inner.conversation import Conversation, load_conversation, local_message
from app.inner.prompt import PromptBuilder
from app.memory import retrieve, store as storage
from app.memory.decay import DAY_SECONDS, decay_memory
from app.memory.retrieve import MemoryRetriever
from app.memory.store import Memory, MemoryStore
from app.persona.card import Card

NOW = 1_795_650_000


@pytest.fixture
def memory_setup(settings):
    settings = replace(settings, embedding=replace(settings.embedding, dimensions=3))
    return settings, MemoryStore(settings.data_dir, settings.embedding)


class StubEmbedder:
    def __init__(self):
        self.queries = []

    async def embed(self, text):
        self.queries.append(text)
        return [1, 0, 0] if "绿茶" in text else [0, 0, 1]


class StubLLM:
    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    async def complete(self, messages):
        self.calls.append(messages)
        return self.reply


def write_card(settings, card_document):
    settings.card.parent.mkdir()
    settings.card.write_text(json.dumps(card_document), encoding="utf-8")


def hit_ids(hits):
    return [memory.id for memory, _ in hits]


def test_retrieval_config_defaults_and_partial_decay_override(settings):
    path = settings.data_dir / "config.yaml"
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    del document["retrieval"]
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    assert load_settings(settings.data_dir).retrieval == RetrievalSettings()
    document["retrieval"] = {"decay_days": {"plan": 3}}
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    assert load_settings(settings.data_dir).retrieval.decay_days == DEFAULT_DECAY_DAYS | {"plan": 3}


def test_context_query_config_defaults_and_partial_override(settings):
    path = settings.data_dir / "config.yaml"
    document = yaml.safe_load(path.read_text())
    assert settings.retrieval.context_query == ContextQuerySettings()
    del document["retrieval"]["context_query"]
    path.write_text(yaml.safe_dump(document))
    assert load_settings(settings.data_dir).retrieval.context_query == ContextQuerySettings()
    document["retrieval"]["context_query"] = {"signals": ["旧话题"], "context_turns": 2}
    path.write_text(yaml.safe_dump(document))
    assert load_settings(settings.data_dir).retrieval.context_query == ContextQuerySettings(
        signals=("旧话题",), context_turns=2,
    )


@pytest.mark.parametrize(("query", "field"), [
    (None, ""), ("true", ""), ({"enabled": 1}, ".enabled"), ({"signals": "上次"}, ".signals"),
    ({"signals": ["上次", " "]}, ".signals"), ({"signals": [123]}, ".signals"),
    ({"short_chars": True}, ".short_chars"), ({"context_turns": 1.5}, ".context_turns"),
    ({"max_query_chars": 0}, ".max_query_chars"), ({"unknown": 1}, ""),
])
def test_context_query_config_rejects_invalid_values(settings, query, field):
    path = settings.data_dir / "config.yaml"
    document = yaml.safe_load(path.read_text())
    document["retrieval"]["context_query"] = query
    path.write_text(yaml.safe_dump(document))
    with pytest.raises(ValueError, match=rf"retrieval\.context_query{field} 必须"):
        load_settings(settings.data_dir)


class RecordingRetriever(MemoryRetriever):
    def __init__(self, settings, store):
        super().__init__(settings, store, None)
        self.queries = []

    async def retrieve(self, text, *, card_id=None, render=None, has_diary=False):
        self.queries.append(text)
        return []


@pytest.fixture
def context_chat(memory_setup, card_document):
    settings, store = memory_setup

    def create(**overrides):
        config = replace(settings, retrieval=replace(
            settings.retrieval, context_query=replace(settings.retrieval.context_query, **overrides),
        ))
        retriever = RecordingRetriever(config, store)
        llm = StubLLM("合成回答")
        chat = Conversation(
            config, PromptBuilder(Card(card_document), config.user_name), llm, archive=None, retriever=retriever,
        )
        return chat, retriever, llm

    return create


async def test_context_query_appends_three_recent_turns_for_recall_and_short_messages(context_chat, caplog):
    caplog.set_level("DEBUG", logger=conversation.__name__)
    chat, retriever, llm = context_chat()
    owner = chat.owner_id
    for text in ("你好！", "外面有朵很大的云", "青色书签放在木盒里", "钥匙也收进抽屉了"):
        await chat.respond(local_message(owner, text))
    recall = "那件事后来呢"
    await chat.respond(local_message(owner, recall))
    await chat.respond(local_message(owner, "然 后……？"))
    await chat.respond(local_message(owner, "我们今晚一起看星星吧"))
    assert retriever.queries == [
        "你好！", "外面有朵很大的云", "青色书签放在木盒里", "钥匙也收进抽屉了",
        "外面有朵很大的云\n合成回答\n青色书签放在木盒里\n合成回答\n钥匙也收进抽屉了\n合成回答\n" + recall,
        "青色书签放在木盒里\n合成回答\n钥匙也收进抽屉了\n合成回答\n那件事后来呢\n合成回答\n然 后……？",
        "我们今晚一起看星星吧",
    ]
    assert [messages[-1]["content"] for messages in llm.calls][-3:] == [recall, "然 后……？", "我们今晚一起看星星吧"]
    assert "改写=True 使用轮数=3" in caplog.text
    assert "改写=False 使用轮数=0" in caplog.text
    assert recall not in caplog.text


async def test_named_recall_selects_history_but_keeps_the_conversation(context_chat):
    chat, retriever, llm = context_chat()
    for question, answer in [
        ("票买好了", "室内乐的演出吧"),
        ("上次修相机花了好久", "现在能用了吧"),
        ("荷塘的灯亮了", "要去夜跑吗"),
    ]:
        llm.reply = answer
        await chat.respond(local_message(chat.owner_id, question))
    text = "上次演出几点？"
    await chat.respond(local_message(chat.owner_id, text))
    assert retriever.queries[-1] == f"票买好了\n室内乐的演出吧\n{text}"
    assert len(retriever.queries) == len(llm.calls) == 4
    assert llm.calls[-1][-1]["content"] == text
    assert any("修相机" in item["content"] for item in llm.calls[-1])


async def test_no_anchor_or_several_matching_turns_keep_the_evidence(context_chat):
    chat, _, _ = context_chat()
    for text in ("展览周末开始", "顺路去吃饭", "展览需要预约"):
        await chat.respond(local_message(chat.owner_id, text))
    query = await chat._retrieval_query("还记得展览吗")
    assert query == "展览周末开始\n合成回答\n展览需要预约\n合成回答\n还记得展览吗"
    assert "顺路去吃饭" in await chat._retrieval_query("还记得花园吗")


async def test_context_query_preserves_batch_text_and_trims_earliest_history(context_chat):
    chat, retriever, llm = context_chat(max_query_chars=17)
    await chat.respond(local_message(chat.owner_id, "应该最先裁掉这部分"))
    messages = [local_message(chat.owner_id, text) for text in ("那件事后来呢", "我想再听听")]
    await chat.respond_batch(messages)
    original = "那件事后来呢\n我想再听听"
    assert retriever.queries[-1] == "合成回答\n" + original
    assert len(retriever.queries[-1]) == 17
    assert llm.calls[-1][-1]["content"] == original

    longer = "那件事后来呢？想起了另一段需要保留的内容。"
    await chat.respond(local_message(chat.owner_id, longer))
    assert retriever.queries[-1] == longer[-17:]
    assert llm.calls[-1][-1]["content"] == longer


async def test_context_query_switch_disables_expansion(context_chat):
    chat, retriever, _ = context_chat(enabled=False)
    texts = ["拿着风筝去了海边", "那件事后来呢", "然后？"]
    for text in texts:
        await chat.respond(local_message(chat.owner_id, text))
    assert retriever.queries == texts


async def test_context_query_discards_stale_context_for_short_messages_but_keeps_explicit_recall(context_chat):
    chat, retriever, _ = context_chat()
    now = NOW
    chat.clock = lambda: now
    old = "那天聊到灯塔"
    await chat.respond(replace(local_message(chat.owner_id, old), ts=now))
    now += 120 * 60
    assert await chat._retrieval_query("嗯？") == f"{old}\n合成回答\n嗯？"

    now += 1
    recall = "那件事后来呢"
    assert await chat._retrieval_query(recall) == f"{old}\n合成回答\n{recall}"
    await chat.respond(replace(local_message(chat.owner_id, "嗯？"), ts=now))
    assert retriever.queries == [old, "嗯？"]


async def test_context_query_dialogue_command_uses_important_memories(context_chat, monkeypatch):
    chat, retriever, llm = context_chat(signals=("怎么看我",))
    await chat.respond(local_message(chat.owner_id, "拿着风筝去了海边"))
    calls = []

    def important_memories(*args, **kwargs):
        calls.append(kwargs)
        return [Memory("合成印象资料", "value", NOW, id=1)]

    monkeypatch.setattr(retriever.store, "important_memories", important_memories)
    await chat.respond(local_message(chat.owner_id, "/你怎么看我"))
    assert len(calls) == 1 and retriever.queries == ["拿着风筝去了海边"]
    assert any("合成印象资料" in message["content"] for message in llm.calls[-1] if message["role"] == "system")


async def test_context_query_recalls_synthetic_memory_from_recent_dialogue(
    memory_setup, card_document, monkeypatch, ranked_retrieval,
):
    settings, store = memory_setup
    monkeypatch.setattr(retrieve, "time", lambda: NOW)
    text = "用月白色陶杯泡绿茶"
    store.insert(Memory(text, "fact", NOW), [1, 0, 0])
    embedder = StubEmbedder()
    llm = StubLLM("合成回答")
    chat = Conversation(
        settings, PromptBuilder(Card(card_document), settings.user_name), llm,
        archive=None, retriever=MemoryRetriever(settings, store, embedder),
    )
    for message in ("之前我们在讨论绿茶", "那件事后来呢", "祝你早安"):
        await chat.respond(local_message(chat.owner_id, message))
    assert embedder.queries == ["之前我们在讨论绿茶", "之前我们在讨论绿茶\n合成回答\n那件事后来呢", "祝你早安"]
    assert any(text in item["content"] for item in llm.calls[1] if item["role"] == "system")
    assert all(text not in item["content"] for item in llm.calls[2])


def test_keyword_index_migrates_atomically_on_open(memory_setup, monkeypatch):
    settings, store = memory_setup
    entry = Memory("{{user}} 喜欢喝绿茶", "preference", NOW, ("source-1",))
    memory_id = store.insert(entry, [1, 0, 0])
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("ALTER TABLE memories DROP COLUMN decayed_at")
        db.execute("UPDATE memory_keywords SET text = (SELECT text FROM memories)")
        db.execute("INSERT INTO extraction_progress VALUES ('fixture.jsonl', 8)")
        db.execute("PRAGMA user_version = 0")
        assert not db.execute("SELECT rowid FROM memory_keywords WHERE memory_keywords MATCH '绿茶'").fetchall()

    def fail_tokenization(text):
        raise RuntimeError("fixture failure")

    with monkeypatch.context() as patch:
        patch.setattr(storage, "keyword_tokens", fail_tokenization)
        with pytest.raises(RuntimeError, match="fixture failure"):
            MemoryStore(settings.data_dir, settings.embedding, initialize=False)
        with closing(sqlite3.connect(store.path)) as db:
            assert db.execute("PRAGMA user_version").fetchone() == (0,)
            assert db.execute("SELECT text FROM memory_keywords").fetchone() == (entry.text,)

    opened = MemoryStore(settings.data_dir, settings.embedding, initialize=False)
    assert hit_ids(opened.search_keywords('"绿茶" AND -')) == [memory_id]
    assert hit_ids(opened.search_keywords("喝绿")) == [memory_id]
    assert hit_ids(opened.search([1, 0, 0])) == [memory_id]
    assert opened.get(memory_id) == replace(entry, id=memory_id)
    assert opened.extraction_offsets() == {"fixture.jsonl": 8}
    with monkeypatch.context() as patch:
        patch.setattr(storage, "keyword_tokens", fail_tokenization)
        MemoryStore(settings.data_dir, settings.embedding, initialize=False)
    assert hit_ids(opened.search_keywords("绿茶")) == [memory_id]


async def test_retrieve_all_visible_in_id_order_without_embedding(memory_setup):
    settings, store = memory_setup
    entry = Memory("合成记录", "fact", NOW, confidence=settings.extraction.min_confidence)
    first = store.insert(replace(entry, state="dormant", scope_card_id="a"), [1, 0, 0])
    for changes in (
        {"state": "superseded"}, {"state": "tombstone"}, {"state": "trash"},
        {"confidence": 0.59}, {"is_canary": True}, {"scope_card_id": "b"},
    ):
        store.insert(replace(entry, **changes), [1, 0, 0])
    last = store.insert(entry, [1, 0, 0])
    embedder = StubEmbedder()
    retriever = MemoryRetriever(settings, store, embedder)
    assert [m.id for m in await retriever.retrieve("无关", card_id="a")] == [first, last]
    assert [m.id for m in await retriever.retrieve("绿茶")] == [last]
    assert embedder.queries == []


async def test_retrieve_falls_back_when_last_entry_exceeds_diary_reserve(memory_setup, card_document):
    settings, store = memory_setup
    first = store.insert(Memory("绿茶", "fact", NOW), [1, 0, 0])
    last = store.insert(Memory("{{char}} 说得对", "quote", NOW), [0, 1, 0])
    prompt = PromptBuilder(Card(card_document), settings.user_name)
    context, _ = prompt.prepare_memories([store.get(first), store.get(last)])
    settings = replace(settings, reflection=replace(settings.reflection, dated_diary_max_chars=20))
    embedder = StubEmbedder()
    for size, has_diary, expected in [
        (len(context) + 20, True, [first, last]), (len(context) + 19, True, [first]),
        (len(context), False, [first, last]), (len(context) - 1, False, [first]),
    ]:
        cfg = replace(settings, retrieval=replace(settings.retrieval, max_total_chars=size))
        hits = await MemoryRetriever(cfg, store, embedder).retrieve(
            "绿茶", now=NOW, has_diary=has_diary, render=lambda text: prompt.card.render(text, user=prompt.user),
        )
        assert [m.id for m in hits] == expected
    assert embedder.queries == ["绿茶", "绿茶"]


async def test_hybrid_ranking_rewards_two_routes_and_removes_duplicates(memory_setup):
    settings, store = memory_setup
    both = Memory("{{user}} 周末喜欢喝绿茶", "preference", NOW, importance=0.8)
    joint_id = store.insert(both, [1, 0, 0])
    semantic_duplicate = store.insert(replace(both, text="周末闲时会泡一壶龙井", importance=0.5), [1, 0.1, 0])
    lexical_duplicate = store.insert(replace(both, importance=0.5), [0, 1, 0])
    keyword_id = store.insert(replace(both, text="泡绿茶时使用陶瓷杯", importance=0.6), [0, 1, 0])
    vector_id = store.insert(replace(both, text="龙井香气足，喝起来清爽", importance=0.6), [0.65, 0, 0.76])
    irrelevant = store.insert(replace(both, text="桌上放着两支铅笔"), [0.5, 0, 0.87])

    hits = await MemoryRetriever(settings, store, StubEmbedder()).retrieve_ranked("绿茶", now=NOW)
    assert [memory.id for memory in hits] == [joint_id, keyword_id, vector_id]
    assert {semantic_duplicate, lexical_duplicate, irrelevant}.isdisjoint(memory.id for memory in hits)


async def test_both_routes_filter_state_confidence_and_canaries(memory_setup):
    settings, store = memory_setup
    entry = Memory("{{user}} 喜欢喝绿茶", "preference", NOW, confidence=settings.extraction.min_confidence)
    for changes in (
        {"state": "dormant"}, {"state": "superseded"}, {"state": "tombstone"}, {"state": "trash"},
        {"confidence": 0.59}, {"is_canary": True},
    ):
        store.insert(replace(entry, **changes), [1, 0, 0])
    wanted = store.insert(entry, [0.99, 0.1, 0])
    assert hit_ids(store.search_keywords("绿茶", limit=1, min_confidence=0.6)) == [wanted]
    assert hit_ids(store.search([1, 0, 0], limit=1, min_confidence=0.6)) == [wanted]
    hits = await MemoryRetriever(settings, store, StubEmbedder()).retrieve_ranked("绿茶", now=NOW)
    assert [memory.id for memory in hits] == [wanted]


async def test_decay_strength_breaks_equal_relevance_and_importance_ties(memory_setup):
    settings, store = memory_setup
    older = Memory("周末照料多肉盆栽", "fact", NOW - 30 * DAY_SECONDS)
    old_id = store.insert(older, [0.8, 0, 0.6])
    new_id = store.insert(replace(older, text="月末去了山间健行", valid_from=NOW), [0, 0.8, 0.6])
    hits = await MemoryRetriever(settings, store, StubEmbedder()).retrieve_ranked("户外", now=NOW)
    assert [hit.id for hit in hits] == [new_id, old_id]


async def test_chat_injects_rendered_and_budgeted_memory_only_in_step_five(
    memory_setup, card_document, monkeypatch,
):
    settings, store = memory_setup
    settings = replace(settings, user_name="新称呼", retrieval=replace(
        settings.retrieval, title="往事资料", max_total_chars=31, max_entry_chars=14,
    ))
    card_document["data"]["name"] = "新卡名"
    card_document["data"]["character_book"] = {"entries": [{"constant": True, "content": "角色后的世界书"}]}
    write_card(settings, card_document)
    first = Memory("{{char}}和{{user}}聊过绿茶。第一段正文很长", "event", NOW, importance=1)
    second = Memory("{{user}}准备了绿茶，还带了一份点心", "event", NOW)
    store.insert(first, [1, 0, 0])
    store.insert(second, [0, 1, 0])
    store.insert(replace(second, text="用石板保存过绿茶"), [0, -1, 0])
    embedder = StubEmbedder()
    llm = StubLLM("晚点出门吧。")
    monkeypatch.setattr(retrieve, "create_embedder", lambda settings, *, timeout_seconds: embedder)
    monkeypatch.setattr(retrieve, "time", lambda: NOW)
    monkeypatch.setattr(conversation, "create_llm", lambda *args, **kwargs: llm)
    chat = load_conversation(settings, fake=False)

    assert await chat.respond(local_message(settings.owner_id, "绿茶")) == llm.reply
    role_lore, block, example = llm.calls[0][4:7]
    assert role_lore["content"] == "角色后的世界书"
    first_rendered = "新卡名和新称呼聊过绿茶。第一段正文很长"
    second_rendered = "新称呼准备了绿茶，还带了一份点心"
    context = f"往事资料\n- {first_rendered[:14]}\n- {second_rendered[:7]}"
    assert block == {"role": "system", "content": context}
    assert len(context) == 31
    assert example == {"role": "user", "content": "早上好。"}

    await chat.respond(local_message(settings.owner_id, "今晚下雨吗"))
    assert embedder.queries == ["绿茶", "今晚下雨吗"]
    assert all("往事资料" not in message["content"] for message in llm.calls[1])
    assert llm.calls[1][-5:-3] == [
        {"role": "user", "content": "绿茶"}, {"role": "assistant", "content": llm.reply},
    ]
    assert [record[2].text for record in chat.archive.pending_records({})] == [
        "绿茶", llm.reply, "今晚下雨吗", llm.reply,
    ]


@pytest.mark.parametrize("failure, expected_context", [
    ("timeout", True), ("both", False), ("missing-key", True), ("missing-db", False), ("model-mismatch", True),
])
async def test_retrieval_degrades_without_losing_the_reply(
    memory_setup, card_document, monkeypatch, caplog, failure, expected_context, ranked_retrieval,
):
    settings, store = memory_setup
    settings = replace(settings, retrieval=replace(settings.retrieval, query_timeout_seconds=0.01))
    write_card(settings, card_document)
    store.insert(Memory("{{user}} 喜欢喝绿茶", "preference", NOW), [1, 0, 0])
    llm = StubLLM("试试龙井。")
    monkeypatch.setattr(conversation, "create_llm", lambda *args, **kwargs: llm)
    monkeypatch.setattr(retrieve, "time", lambda: NOW)

    class TimeoutEmbedder:
        async def embed(self, text):
            await asyncio.Event().wait()

    if failure == "missing-key":
        monkeypatch.setenv("SILICONFLOW_API_KEY", "")
    else:
        def create_embedder(settings, *, timeout_seconds):
            assert timeout_seconds == 0.01
            assert settings.embedding.timeout_seconds == 30
            return TimeoutEmbedder()

        monkeypatch.setattr(retrieve, "create_embedder", create_embedder)
    if failure == "missing-db":
        store.path.unlink()
    if failure == "model-mismatch":
        settings = replace(settings, embedding=replace(settings.embedding, model="fixture-other-model"))

    chat = load_conversation(settings, fake=False)
    if failure == "both":
        with closing(sqlite3.connect(store.path)) as db, db:
            db.execute("DROP TABLE memory_keywords")

    async with asyncio.timeout(2):
        assert await chat.respond(local_message(settings.owner_id, "绿茶")) == llm.reply
    assert any(msg["content"].startswith("背景资料\n") for msg in llm.calls[0]) == expected_context
    assert len([record for record in caplog.records if record.name == retrieve.__name__]) == 1


@pytest.mark.parametrize(("failed_method", "expected_route"), [
    ("search_keywords", "vector"), ("embeddings", "keyword"), ("decay_active", "keyword"),
])
async def test_retrieval_errors_fall_back_to_the_available_route(
    memory_setup, monkeypatch, caplog, failed_method, expected_route,
):
    settings, store = memory_setup
    keyword_id = store.insert(Memory("喜欢喝绿茶", "preference", NOW), [0, 1, 0])
    vector_id = store.insert(Memory("周末泡龙井", "preference", NOW), [1, 0, 0])
    embedder = StubEmbedder()

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("fixture failure")

    monkeypatch.setattr(store, failed_method, fail)
    hits = await MemoryRetriever(settings, store, embedder).retrieve_ranked("绿茶", now=NOW)
    assert [hit.id for hit in hits] == [keyword_id if expected_route == "keyword" else vector_id]
    assert embedder.queries == (["绿茶"] if failed_method != "decay_active" else [])
    assert len([record for record in caplog.records if record.name == retrieve.__name__]) == 1


@pytest.mark.parametrize("kind, days", DEFAULT_DECAY_DAYS.items())
async def test_type_decay_uses_its_baseline_and_moves_below_threshold_to_dormant(memory_setup, kind, days):
    settings, store = memory_setup
    assert settings.retrieval.decay_days[kind] == days
    memory_id = store.insert(Memory("龙井绿茶", kind, NOW), [1, 0, 0])
    retriever = MemoryRetriever(settings, store, None)
    boundary = NOW + int(days * DAY_SECONDS)
    assert [hit.id for hit in await retriever.retrieve_ranked("绿茶", now=boundary)] == [memory_id]
    assert store.get(memory_id).strength == pytest.approx(settings.retrieval.dormant_threshold)
    assert not await retriever.retrieve_ranked("绿茶", now=boundary + 1)
    assert store.get(memory_id).state == "dormant"


async def test_future_plan_importance_and_recall_daily_halving(memory_setup):
    settings, store = memory_setup
    future = Memory("计划买绿茶", "plan", NOW + DAY_SECONDS)
    elapsed = Memory("过去买过绿茶", "plan", NOW - 2 * DAY_SECONDS - 1)
    plan_id = store.insert(future, [1, 0, 0])
    expired = store.insert(elapsed, [0, 1, 0])
    important = store.insert(replace(elapsed, text="下午预订绿茶", importance=1), [0, 0, 1])
    recalled_entry = Memory("新家准备存绿茶", "plan", NOW - DAY_SECONDS, recall_count=5)
    recalled = store.insert(recalled_entry, [0, -1, 0])
    retriever = MemoryRetriever(settings, store, None)

    hits = await retriever.retrieve_ranked("绿茶", now=NOW)
    assert {hit.id for hit in hits} == {plan_id, important, recalled}
    assert store.get(plan_id).strength == 1
    assert store.get(expired).state == "dormant"
    first = store.get(recalled)
    assert first.strength > 0.1 ** (1 / 2)
    assert first.recall_count == 2
    await retriever.retrieve_ranked("绿茶", now=NOW + 5)
    assert store.get(recalled) == first
    await retriever.retrieve_ranked("绿茶", now=NOW + DAY_SECONDS)
    second = store.get(recalled)
    assert second.recall_count == 1
    assert second.strength == pytest.approx(decay_memory(recalled_entry, NOW + DAY_SECONDS, settings.retrieval).strength)


async def test_recent_reinforcement_does_not_postpone_daily_recall_halving(memory_setup):
    settings, store = memory_setup
    entry = Memory("喜欢喝绿茶", "preference", NOW, recall_count=2, strength=0.6)
    memory_id = store.insert(entry, [1, 0, 0])
    retriever = MemoryRetriever(settings, store, None)
    boundary = NOW + DAY_SECONDS
    recent_recall = boundary - 600
    await retriever.reinforce([(memory_id, entry.text)], "喜欢喝绿茶", now=recent_recall)
    reinforced = store.get(memory_id)
    assert reinforced.recall_count == 3

    await retriever.retrieve_ranked("绿茶", now=boundary)
    decayed = store.get(memory_id)
    assert decayed.last_recalled_at == recent_recall
    assert decayed.decayed_at == boundary
    assert decayed.recall_count == 1
    expected_strength = reinforced.strength * 0.1 ** (600 / DAY_SECONDS / (60 * (1 + 0.5 * 2)))
    assert decayed.strength == pytest.approx(expected_strength)
    await retriever.reinforce([(memory_id, entry.text)], "喜欢喝绿茶", now=boundary)
    assert store.get(memory_id) == decayed


async def test_chat_reinforces_only_visible_terms_used_in_reply_and_enforces_cooldown(
    memory_setup, card_document, monkeypatch,
):
    settings, store = memory_setup
    settings = replace(settings, user_name="当前称呼", retrieval=replace(settings.retrieval, max_entry_chars=20))
    write_card(settings, card_document)
    entry = Memory("{{user}} 喝绿茶搭配柠檬和蜂蜜", "preference", NOW, strength=0.6)
    used = store.insert(entry, [1, 0, 0])
    unused = store.insert(replace(entry, text="{{user}} 清晨经常在书房看画册"), [0.8, 0.6, 0])
    truncated = store.insert(replace(entry, text="{{user}} 周日会带保温杯去植物园，回家用绿茶搭配柠檬和蜂蜜"), [0.8, 0, 0.6])
    llm = StubLLM("当前称呼，绿茶搭配柠檬和蜂蜜挺好。")
    clock = NOW
    monkeypatch.setattr(conversation, "create_llm", lambda *args, **kwargs: llm)
    monkeypatch.setattr(retrieve, "create_embedder", lambda settings, *, timeout_seconds: StubEmbedder())
    monkeypatch.setattr(retrieve, "time", lambda: clock)
    chat = load_conversation(settings, fake=False)

    async def respond():
        await chat.respond(local_message(settings.owner_id, "绿茶"))

    await respond()
    block = next(msg["content"] for msg in llm.calls[0] if msg["content"].startswith("背景资料"))
    assert "书房看画册" in block and "带保温杯去植物园" in block
    assert block.count("柠檬") == 1
    after_first = store.get(used)
    assert after_first.strength == pytest.approx(0.62)
    assert after_first.last_recalled_at == NOW
    assert after_first.recall_count == 1
    assert store.get(unused).last_recalled_at is None
    assert store.get(truncated).last_recalled_at is None

    clock = NOW + 3599
    await respond()
    assert store.get(used) == after_first
    clock = NOW + 3600
    await respond()
    assert store.get(used).last_recalled_at == clock
    assert store.get(used).recall_count == 2
