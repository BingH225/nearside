import asyncio
import json
import shutil
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import load_settings
from app.core.archive import DailyArchive
from app.core.messages import Message
from app.inner.conversation import Conversation, PrivateReplies, load_prompt
from app.inner.memory_turn import ChatMemory
from app.inner.recall import _options
from app.llm.deepseek import InvalidModelOutput, LLMError
from app.llm.embedding import FakeEmbedder
from app.memory.control import MemoryControl
from app.memory.extract import Extractor
from app.memory.retrieve import MemoryRetriever
from app.memory.store import Memory, MemoryStore, MergePlan
from app.reflection.service import Reflector


NOW = 1798000000
ITEM = {"scope": "item", "target": "蓝船"}
FAILED = {"status": "failed", "count": 0, "action": "处理出错，没有办成（不是没找到）"}
PROMPT = SimpleNamespace(card=SimpleNamespace(render=lambda text, **kw: text), user="测试")


@pytest.fixture
def ctrl(tmp_path, monkeypatch):
    monkeypatch.setattr("app.inner.recall.time", lambda: NOW)
    shutil.copyfile(Path("config.example.yaml"), tmp_path / "config.yaml")
    cfg = load_settings(tmp_path)
    cfg = replace(cfg, embedding=replace(cfg.embedding, dimensions=3))
    store = MemoryStore(tmp_path, cfg.embedding)
    ex = Extractor(DailyArchive(tmp_path, cfg.archive_timezone), store, cfg.owner_id, cfg.extraction,
                   AsyncMock(), FakeEmbedder(3))
    ex.llm.complete.return_value = '{"memories":[]}'
    return MemoryControl(cfg, ex, AsyncMock())


def msg(ctrl, mid="control", text="测试"):
    return Message("inner", "qq", "private", ctrl.settings.owner_id, mid, text, NOW, False, card_id="a")


def add(ctrl, text="蓝船", **kwargs):
    memory = replace(Memory(text, "fact", NOW - 1, ("m",), source_at=NOW - 1), **kwargs)
    return ctrl.store.insert(memory, [1, 0, 0])


def locate(ctrl, *matches, candidates=(), message_ids=()):
    ctrl.locator.complete.return_value = json.dumps({
        "matches": matches, "candidates": candidates, "message_ids": message_ids,
    })


def extracted(mid, text):
    return json.dumps({"memories": [dict(text=text, source_msg_ids=[mid], type="fact", confidence=1,
                                         importance=.3, valid_from="2026-12-22", scene=None)]})


def visible(ctrl):
    return [m.text for m in ctrl.store.visible_memories(card_id="a", min_confidence=0)]


PARTS = [{"text": "蓝船", "hit": True}, {"text": "绿舟", "hit": False}]


async def test_split_forget_restore_and_purge(ctrl):
    store = ctrl.store
    old = add(ctrl, "蓝船和绿舟", importance=.8, confidence=.9, scope_card_id="a")
    locate(ctrl, {"id": old, "parts": PARTS})
    result = await ctrl.execute_checked("forget", ITEM, msg(ctrl), [])
    assert result["count"] == 1 and "蓝船" not in str(result)
    assert visible(ctrl) == ["绿舟"] and store.get(old).state == "superseded"
    assert store.get(3) == replace(store.get(old), id=3, state="active", invalid_at=None, text="绿舟")
    retriever = MemoryRetriever(ctrl.settings, store, None)
    assert list(_options(retriever, "a", PROMPT, "绿舟").values()) == ["绿舟"]
    assert store.pending_cleanups()[0].text == "蓝船"
    assert store.restore_memory(2, NOW) and visible(ctrl) == ["蓝船", "绿舟"]
    task = store.remove_memory(2, "trash", NOW, [])
    store.finish_cleanup(task)
    assert store.purge_trash(NOW + 1) == 1
    assert store.get(1) is store.get(2) is None and visible(ctrl) == ["绿舟"]
    with closing(store._connect()) as db:
        assert not db.execute("SELECT 1 FROM memory_keywords WHERE rowid IN (1, 2)").fetchall()
        assert tuple(db.execute("SELECT * FROM memory_operations").fetchone()) == (
            "control", "forget", "ok", "[2]", NOW,
        )


@pytest.mark.parametrize("kind,parts", [
    ("fact", PARTS[:1]), ("fact", [PARTS[0], {"text": "绿舟99", "hit": False, "category": "经历"}]),
    ("quote", PARTS),
])
async def test_invalid_or_quote_stays_whole(ctrl, kind, parts):
    add(ctrl, "蓝船和绿舟", type=kind)
    locate(ctrl, {"id": 1, "parts": parts})
    result = await ctrl.execute_checked("pause", ITEM, msg(ctrl), [])
    assert result["collateral"][0]["also_affected"] and "蓝船" not in str(result)
    assert visible(ctrl) == [] and ctrl.store.get(1).paused


async def test_pause_gates_and_resume(ctrl):
    store = ctrl.store
    add(ctrl, importance=1)
    add(ctrl, "蓝船原型", state="dormant")
    add(ctrl, "海图", source_msg_ids=("n",))
    add(ctrl, "跨卡", scope_card_id="b")
    add(ctrl, "探针", is_canary=True, scope_card_id="b")
    add(ctrl, "蓝船模型", confidence=.01)
    store.keep_thread("a", "m", "蓝船")
    store.finish_reflection("1", MergePlan(NOW, 0, [(1, 3, "conflict")]))
    locate(ctrl, {"id": 1}, {"id": 2}, {"id": 6})
    result = await ctrl.execute_checked("pause", ITEM, msg(ctrl), [])
    assert result["count"] == 3 and "蓝船" not in str(result)
    payload = json.loads(ctrl.locator.complete.call_args.args[0][-1]["content"])
    assert [m["id"] for m in payload["memories"]] == [1, 2, 3, 6]
    retriever = MemoryRetriever(ctrl.settings, store, ctrl.extractor.embedder)

    def check(paused):
        assert ("蓝船" in visible(ctrl)) != paused
        assert (1 in [m.id for m in store.important_memories(NOW, min_confidence=0, limit=10)]) != paused
        assert (1 in [m.id for m in store.profile_memories(0)]) != paused
        assert (1 in [m.id for m in store.new_memories(0, NOW, [])]) != paused
        assert (1 in [m.id for m, _ in store.search([1, 0, 0])]) != paused
        assert bool(store.search_keywords("蓝船")) != paused
        assert bool(store.pending_conflicts(after=0)) != paused
        assert bool(store.dormant_between(0, NOW, limit=10)) != paused
        assert bool(_options(retriever, "a", PROMPT, "蓝船")) != paused
        assert bool(store.open_threads("a")) != paused
        assert ("m" in store.suppressed_source_ids()) == paused
        with closing(store._connect()) as db:
            assert not db.execute("SELECT * FROM suppressed_archive_sources").fetchall()
            assert bool(store.invalid_profile_sources(db, [[1]])) == paused

    check(True)
    assert any(m.id == 1 for m in await retriever.command_matches("蓝船", state=None))
    store.finish_reflection("2", MergePlan(NOW, 0, [(2, 3, "new_contains_old")]))
    assert store.get(2).state == "dormant"
    ctrl.locator.reset_mock()
    await ctrl.execute_checked("resume", {"scope": "all"}, msg(ctrl, "release"), [])
    ctrl.locator.complete.assert_not_called()
    check(False)


async def test_pending_previous_and_failure(ctrl):
    ex = ctrl.extractor
    prior = msg(ctrl, "prev", "蓝船")
    ex.archive.append(prior)
    ex.llm.complete.side_effect = LLMError("offline")
    assert await ctrl.execute("forget", ITEM, msg(ctrl), [prior]) == FAILED
    assert not ctrl.store.extraction_offsets()
    ex.llm.complete.side_effect = None
    ex.llm.complete.return_value = extracted("prev", "蓝船")
    await ctrl.execute_checked("forget", {"scope": "previous"}, msg(ctrl), [prior])
    assert ctrl.store.get(1).state == "trash"
    ctrl.locator.complete.assert_not_called()


@pytest.mark.parametrize("invalid", [
    {"tool": "unknown", "scope": "item", "target": "蓝船"},
    {"tool": "pause", "scope": "all"},
    {"tool": "forget", "scope": "item"},
])
async def test_decision_rejects_whole_batch_before_applying(ctrl, invalid):
    decider = AsyncMock()
    decider.complete.return_value = json.dumps({
        "quote": "合成要求", "calls": [{"tool": "dont_store", "scope": "current"}, invalid],
    })
    with pytest.raises(InvalidModelOutput):
        await ctrl.decide_and_apply(decider, msg(ctrl), [])
    assert not ctrl.store.suppressed_source_ids()


async def test_dont_store(ctrl):
    ex = ctrl.extractor
    whole, partial = msg(ctrl, "whole"), msg(ctrl, "partial")
    ex.archive.append(whole)
    await ctrl.execute_checked("dont_store", {"scope": "current"}, whole, [])
    ex.llm.complete.assert_not_called()
    ex.archive.append(partial)
    ex.llm.complete.return_value = extracted("partial", "绿舟")
    await ctrl.execute_checked("dont_store", ITEM, partial, [])
    assert await ex.run_pending(force=True) == 0
    assert json.loads(ex.llm.complete.call_args.args[0][-1]["content"])["skip"] == "蓝船"
    assert visible(ctrl) == ["绿舟"]
    assert ctrl.store.suppressed_source_ids() == {"whole", "partial"}


@pytest.mark.parametrize("found", [True, False])
async def test_remember_avoids_duplicates(ctrl, found):
    source = msg(ctrl)
    ctrl.extractor.archive.append(source)
    ctrl.extractor.llm.complete.side_effect = [
        extracted("control", "蓝船") if found else '{"memories":[]}',
        '{"text":"蓝船","type":"fact","scene":null}',
    ]
    await ctrl.execute_checked("remember", ITEM, source, [])
    assert visible(ctrl) == ["蓝船"] and ctrl.store.get(1).importance == 1
    assert ctrl.extractor.llm.complete.await_count == (1 if found else 2)


async def test_ambiguous_and_out_of_scope(ctrl):
    add(ctrl)
    add(ctrl, scope_card_id="b")
    locate(ctrl, candidates=[{"id": 1}])
    assert (await ctrl.execute("pause", ITEM, msg(ctrl), []))["status"] == "ask"
    locate(ctrl, {"id": 1}, {"id": 2})
    with pytest.raises(LLMError):
        await ctrl.execute_checked("pause", ITEM, msg(ctrl), [])
    assert visible(ctrl) == ["蓝船"]


async def test_previous_multisource_rollback(ctrl, monkeypatch):
    add(ctrl, "蓝船和绿舟", source_msg_ids=("m", "n"))
    locate(ctrl, {"id": 1, "parts": PARTS})
    def fail(*args, **kwargs):
        raise RuntimeError("模拟写入失败")

    monkeypatch.setattr(ctrl.store, "remove_memory", fail)
    result = await ctrl.execute("forget", {"scope": "previous"}, msg(ctrl), [msg(ctrl, "m")])
    assert result == FAILED
    assert visible(ctrl) == ["蓝船和绿舟"] and not ctrl.store.get(2) and not ctrl.store.suppressed_source_ids()


async def test_paused_history_after_reload_and_selective_resume(ctrl):
    archive = ctrl.extractor.archive
    archive.append(msg(ctrl, "m", "蓝船和绿舟"))
    archive.append(replace(msg(ctrl, "r"), is_self=True, sender_id="assistant", reply_to=["m"]))
    ctrl.extractor.llm.complete.return_value = extracted("m", "蓝船和绿舟")
    locate(ctrl, {"id": 1, "parts": PARTS})
    await ctrl.execute_checked("pause", ITEM, msg(ctrl), [])
    store = ctrl.store
    retriever = MemoryRetriever(ctrl.settings, store, None)
    chat = Conversation(ctrl.settings, PROMPT, AsyncMock(), archive=archive, retriever=retriever, card_id="a")
    night = Reflector(ctrl.settings, archive, store, AsyncMock(), AsyncMock())

    def night_reads():
        return night._archive_day(NOW - 1, NOW + 1, store.suppressed_source_ids())[0]

    assert not await chat._prompt_history() and not night_reads() and store.paused_days("a")
    assert visible(ctrl) == ["绿舟"]
    assert list(_options(retriever, "a", PROMPT, "绿舟").values()) == ["绿舟"]
    locate(ctrl, {"id": 2})
    await ctrl.execute_checked("resume", ITEM, msg(ctrl, "release"), [])
    payload = json.loads(ctrl.locator.complete.call_args.args[0][-1]["content"])
    assert [m["id"] for m in payload["memories"]] == [2]
    assert await chat._prompt_history() and night_reads() and not store.paused_days("a")
    assert visible(ctrl) == ["蓝船", "绿舟"]


async def test_decision_ignores_calls_with_blank_quote_and_only_sees_paused_for_current_card(ctrl):
    decider = AsyncMock()
    decider.complete.return_value = json.dumps({
        "quote": "  ", "calls": [{"tool": "pause", **ITEM}],
    })
    history = [msg(ctrl, "p", "绿舟"), replace(msg(ctrl, "r"), is_self=True)]
    add(ctrl, "其他卡", paused=True, scope_card_id="b")
    add(ctrl, "正常条目")
    assert await ctrl.decide_and_apply(decider, msg(ctrl), history) == {"decision": "none", "calls": []}
    messages = decider.complete.call_args.args[0]
    assert [m["role"] for m in messages] == ["system", "user"]
    assert json.loads(messages[1]["content"]) == {
        "message": "测试", "dialogue": [{"id": "p", "speaker": "user", "text": "绿舟"},
                                         {"id": "r", "speaker": "assistant", "text": "测试"}],
    }
    add(ctrl, "蓝船", scope_card_id="a", paused=True)
    assert not await ctrl.decide(decider, msg(ctrl), history)
    assert json.loads(decider.complete.call_args.args[0][1]["content"])["paused"] == ["蓝船"]
    decider.complete.return_value = decision("resume", scope="all", target="多余目标")
    assert await ctrl.decide(decider, msg(ctrl), history) == [("resume", {"scope": "all"})]
    ctrl.locator.complete.assert_not_called()


@pytest.mark.parametrize("tool", ["pause", "forget"])
async def test_item_only_extracts_other_facts_from_current_turn(ctrl, tool):
    ex = ctrl.extractor
    prior, source = msg(ctrl, "p", "蓝船"), msg(ctrl, "c", "处理蓝船。我还买了绿舟。")
    # Archive order matters even when the two user messages share a timestamp.
    ex.archive.append(prior)
    ex.archive.append(source)
    ex.llm.complete.side_effect = [extracted("p", "蓝船"), extracted("c", "绿舟")]
    locate(ctrl, {"id": 1}, message_ids=["earlier", "p"])
    result = await ctrl.execute_checked(tool, ITEM, source, [msg(ctrl, "earlier", "蓝船"), prior])
    assert result["count"] == 1 and visible(ctrl) == ["绿舟"]
    assert ("earlier" in ctrl.store.suppressed_source_ids()) == (tool == "forget")
    if tool == "pause":
        assert ctrl.store.get(1).paused
    else:
        assert ctrl.store.get(1).state == "trash"
    assert ctrl.store.get(2).source_msg_ids == ("c",)
    assert await ex.run_pending(force=True) == 0
    first, second = [json.loads(c.args[0][1]["content"]) for c in ex.llm.complete.call_args_list]
    assert [m["message_id"] for m in first["messages"]] == ["p"]
    assert [m["message_id"] for m in second["messages"]] == ["c"] and second["skip"] == "蓝船"
    offered = json.loads(ctrl.locator.complete.call_args.args[0][1]["content"])["memories"]
    assert [m["source_ids"] for m in offered] == [["p"]]


@pytest.mark.parametrize("scope", ["item", "previous"])
async def test_forget_dialogue_without_memory(ctrl, scope):
    ex = ctrl.extractor
    prior = msg(ctrl, "p", "蓝船")
    reply = replace(msg(ctrl, "r", "你说的是蓝船"), is_self=True, sender_id="assistant", reply_to=["p"])
    source = msg(ctrl)
    for message in (prior, reply, source):
        ex.archive.append(message)
    locate(ctrl, message_ids=["p", "r"])
    result = await ctrl.execute_checked("forget", ITEM if scope == "item" else {"scope": scope}, source, [prior, reply])
    assert result["status"] == "ok" and result["count"] == 0 and result["excluded_messages"] == 1
    assert ctrl.locator.complete.await_count == (scope == "item")
    excluded = ctrl.store.suppressed_source_ids()
    assert not ex.archive.recent_turn_messages(ctrl.settings.owner_id, 12, card_id="a", excluded_source_ids=excluded)
    assert excluded == {"p", "control"} and not visible(ctrl)


async def test_forget_item_without_match_excludes_current_and_extracts_other_facts_once(ctrl):
    source = msg(ctrl, text="蓝船和红帆的事别留。我还买了绿舟。")
    ex = ctrl.extractor
    ex.archive.append(source)
    ex.llm.complete.return_value = extracted(source.message_id, "绿舟")
    locate(ctrl)
    calls = [("forget", ITEM), ("forget", {"scope": "item", "target": "红帆"})]
    results = await ctrl.apply(calls, source, [msg(ctrl, "p")], checked=True)
    for row in results:
        assert row["result"] == {"status": "no_match", "count": 0, "action": "没有找到以前的记录，这条消息也不留存"}
    assert ctrl.store.suppressed_source_ids() == {source.message_id}
    assert await ex.run_pending(force=True) == 0
    assert visible(ctrl) == ["绿舟"]
    assert ex.llm.complete.await_count == 1
    payload = json.loads(ex.llm.complete.call_args.args[0][1]["content"])
    assert payload["skip"] == "蓝船、红帆"


@pytest.mark.parametrize("message_ids", [["p", "missing"], ["p", 1], "p"])
async def test_locate_rejects_invalid_message_ids(ctrl, message_ids):
    history = [msg(ctrl, "p"), replace(msg(ctrl, "r"), is_self=True)]
    locate(ctrl, message_ids=message_ids)
    assert await ctrl.execute("forget", ITEM, msg(ctrl), history) == FAILED
    assert not ctrl.store.suppressed_source_ids()


async def test_resume_ignores_invalid_locate_message_ids(ctrl):
    memory_id = add(ctrl, paused=True)
    locate(ctrl, {"id": memory_id}, message_ids=["m", "missing"])
    result = await ctrl.execute_checked("resume", ITEM, msg(ctrl), [msg(ctrl, "m")])
    assert result["status"] == "ok" and result["count"] == 1
    assert not ctrl.store.get(memory_id).paused
    assert not ctrl.store.suppressed_source_ids()


async def test_pause_without_memory_does_not_suppress_dialogue(ctrl):
    prior = msg(ctrl, "p")
    assert (await ctrl.execute("pause", ITEM, msg(ctrl), [prior]))["status"] == "no_match"
    assert not ctrl.store.suppressed_source_ids()


async def test_selective_extraction_failure_leaves_current_for_normal_extraction(ctrl):
    ex = ctrl.extractor
    source = msg(ctrl, "c", "处理蓝船，还有绿舟")
    ex.archive.append(source)
    locate(ctrl, {"id": add(ctrl)}, message_ids=["m"])
    ex.llm.complete.side_effect = [LLMError("offline"), extracted("c", "绿舟")]
    assert await ctrl.execute("forget", ITEM, source, [msg(ctrl, "m")]) == FAILED
    assert not ctrl.store.suppressed_source_ids() and visible(ctrl) == ["蓝船"]
    assert await ex.run_pending(force=True) == 1 and visible(ctrl) == ["蓝船", "绿舟"]
    assert "skip" not in json.loads(ex.llm.complete.call_args.args[0][1]["content"])


def decision(tool=None, **args):
    return json.dumps({
        "quote": "合成要求" if tool else "", "calls": [{"tool": tool, **args}] if tool else [],
    })


@pytest.fixture
def chat(ctrl):
    cfg = ctrl.settings
    model = AsyncMock()
    model.prompts = []
    model.drafted = asyncio.Event()

    async def complete(messages, *, json_mode=False):
        model.prompts.append(messages)
        model.drafted.set()
        line = f"回复{len(model.prompts)}"
        if json_mode:
            return json.dumps({"action": "keep", "gate": "open", "lines": [line]})
        return line

    model.complete.side_effect = complete
    chat = Conversation(
        cfg, load_prompt(cfg, Path("evals/fixtures/test_card.json")), model, archive=ctrl.extractor.archive,
        retriever=MemoryRetriever(cfg, ctrl.store, None), card_id="a", clock=lambda: NOW,
    )
    chat.memory = ChatMemory(ctrl, AsyncMock())
    return chat


def private(chat, typing=lambda _: None):
    stream = PrivateReplies(chat, typing, lambda: pytest.fail("异步生成失败"))
    stream.live.settle = 0
    stream.live.duration = lambda *args, **kwargs: 0
    return stream


async def respond(chat, message, live):
    sent = []
    chat.on_archived = lambda m: sent.append(m.text) if m.is_self else None
    if live:
        stream = private(chat)
        stream.receive(replace(message, platform="web"))
        await stream.live.front
        await stream.live.close()
    else:
        await chat.respond_batch([message])
    return sent


def results(prompt):
    return next(json.loads(m["content"].split("\n", 1)[1]) for m in prompt
                if m["content"].startswith("记忆系统处理结果"))


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize("outcome", ["none", "error", "pause", "ask", "failed"])
async def test_chat_memory_decision(ctrl, chat, live, outcome, caplog):
    key = add(ctrl, "合成蓝船模型")
    if outcome == "ask":
        locate(ctrl, candidates=[{"id": key}])
    elif outcome == "failed":
        ctrl.locator.complete.side_effect = LLMError("offline")
    else:
        locate(ctrl, {"id": key})

    async def judge(*args, **kwargs):
        await chat.llm.drafted.wait()
        if outcome == "error":
            raise LLMError("offline")
        return decision() if outcome == "none" else decision("pause", **ITEM)

    chat.memory.judge.complete.side_effect = judge
    async with asyncio.timeout(5):
        sent = await respond(chat, msg(ctrl, text="这次的消息"), live)
    assert chat.memory.judge.complete.await_count == 1
    prompts = chat.llm.prompts
    assert "合成蓝船模型" in str(prompts[0]) and "记忆系统处理" in str(prompts[0])
    if outcome in ("none", "error"):
        assert len(prompts) == 1 and sent == ["回复1"]
        assert ("记忆指令判断失败" in caplog.text) == (outcome == "error")
        return
    assert len(prompts) == 2 and sent == ["回复2"]
    assert {"role": "user", "content": "这次的消息"} in prompts[1]
    row, = results(prompts[1])
    assert row["tool"] == "pause" and row["target"] == "蓝船"
    if outcome == "pause":
        assert "合成蓝船模型" not in str(prompts[1])
        assert row["status"] == "ok" and row["count"] == 1 and row["action"] == "已暂停"
    elif outcome == "ask":
        assert row["status"] == "ask" and row["candidates"] == ["合成蓝船模型"]
    else:
        assert row == {"tool": "pause", "target": "蓝船", **FAILED}


async def test_remember_does_not_extract_later_restricted_message(ctrl, chat):
    async def decide(judge, source, history):
        return [("remember", ITEM)] if source.message_id == "one" else [("dont_store", {"scope": "current"})]

    ctrl.decide = decide
    ctrl.extractor.llm.complete.return_value = extracted("one", "蓝船")
    await chat.respond_batch([msg(ctrl, "one"), msg(ctrl, "two")])
    await ctrl.extractor.run_pending(force=True)
    payload = json.loads(ctrl.extractor.llm.complete.call_args.args[0][-1]["content"])
    assert [m["message_id"] for m in payload["messages"]] == ["one"]
    assert visible(ctrl) == ["蓝船"] and "two" in ctrl.store.suppressed_source_ids()


async def test_batch_followups_order_and_history(ctrl, chat):
    key = add(ctrl, paused=True)
    first_ready = asyncio.Event()
    histories = {}

    async def decide(judge, source, history):
        histories[source.message_id] = [m.message_id for m in history]
        if source.message_id == "one":
            await first_ready.wait()
            return [("resume", {"scope": "all"})]
        if source.message_id == "two":
            first_ready.set()
            return [("pause", ITEM)]
        return [("resume", {"scope": "all"})]

    ctrl.decide = AsyncMock(side_effect=decide)
    locate(ctrl, {"id": key})
    async with asyncio.timeout(5):
        reply = await chat.respond_batch([msg(ctrl, "one"), msg(ctrl, "two")],
                                         collect_followups=lambda: [msg(ctrl, "three")])
    assert histories == {"one": [], "two": ["one"], "three": ["one"]}
    assert reply == f"回复{len(chat.llm.prompts)}"
    assert [r["tool"] for r in results(chat.llm.prompts[-1])] == ["resume", "pause", "resume"]
    assert not ctrl.store.get(key).paused


@pytest.mark.parametrize("switch", [False, True])
async def test_memory_survives_interruption(ctrl, chat, switch):
    key = add(ctrl, paused=True, scope_card_id="a")
    chat.memory.judge.complete.side_effect = [decision("resume", scope="all"), decision(), decision()]
    started, release = asyncio.Event(), asyncio.Event()
    apply = ctrl.apply

    async def blocked(calls, source, history):
        started.set()
        await release.wait()
        return await apply(calls, source, history)

    ctrl.apply = AsyncMock(side_effect=blocked)
    typing = []
    stream = private(chat, typing.append)
    if switch:
        stream.live.settle = 60
    stream.receive(msg(ctrl, "first"))
    await asyncio.wait_for(started.wait(), 3)
    assert typing == [True]
    if switch:
        assert not chat.llm.prompts
        stream.live.stop()
        chat.card_id = "b"
        stream = private(chat, typing.append)
    else:
        await asyncio.wait_for(chat.llm.drafted.wait(), 3)
        chat.llm.drafted.clear()
    stream.receive(msg(ctrl, "second"))
    await asyncio.wait_for(chat.llm.drafted.wait(), 3)
    assert not stream.outputs
    release.set()
    await asyncio.wait_for(stream.live.front, 3)
    assert ctrl.apply.await_count == 1 and not ctrl.store.get(key).paused
    if switch:
        assert stream.outputs == ["回复1"] and "记忆系统处理结果" not in str(chat.llm.prompts[-1])
    else:
        assert stream.outputs == ["回复3"] and results(chat.llm.prompts[-1])[0]["tool"] == "resume"
    stream.receive(msg(ctrl, "third"))
    await stream.live.front
    assert "记忆系统处理结果" not in str(chat.llm.prompts[-1])
    assert chat.memory.judge.complete.await_count == 3
    await stream.live.close()


@pytest.mark.parametrize("cancel", [False, True])
async def test_cleanup_runs_after_tool_returns(ctrl, monkeypatch, cancel):
    started, finish = asyncio.Event(), asyncio.Event()

    async def clean(settings, store, locator, cleanup_id, now):
        started.set()
        await finish.wait()
        store.finish_cleanup(cleanup_id)

    monkeypatch.setattr("app.memory.control.clean_removed", clean)
    locate(ctrl, {"id": add(ctrl)})
    result = await asyncio.wait_for(ctrl.execute("forget", ITEM, msg(ctrl), []), 3)
    assert result["status"] == "ok"
    await asyncio.wait_for(started.wait(), 3)
    assert ctrl.store.pending_cleanups()
    if not cancel:
        finish.set()
    await asyncio.wait_for(ctrl.wait_cleanups(cancel=cancel), 3)
    assert bool(ctrl.store.pending_cleanups()) == cancel


async def test_cli_judges_only_ordinary_messages_with_visible_history(ctrl, chat):
    archive = ctrl.extractor.archive
    for i in range(14):
        source = replace(msg(ctrl, str(i)), platform="cli")
        archive.append(source)
        archive.append(replace(source, is_self=True, message_id=f"r{i}", reply_to=[source.message_id]))
    add(ctrl, paused=True, source_msg_ids=("13",))
    chat.memory.judge.complete.return_value = decision()
    await chat.respond(replace(msg(ctrl, "view", "/你怎么看我"), platform="cli"))
    chat.memory.judge.complete.assert_not_called()
    await chat.respond(replace(msg(ctrl, "new"), platform="cli"))
    prompt = chat.memory.judge.complete.call_args.args[0]
    dialogue = json.loads(prompt[-1]["content"])["dialogue"]
    assert [m["id"] for m in dialogue if m["speaker"] == "user"] == [*map(str, range(2, 13)), "view"]


async def test_live_discards_thread_and_thinking_before_using_decision(ctrl, chat):
    chat.memory.judge.complete.return_value = decision("dont_store", scope="current")
    chat.llm.complete.side_effect = [
        json.dumps(dict(action="think", topic="旧思路", gate="open", lines=["旧稿"], thread={"wait": "测试"})),
        json.dumps(dict(action="keep", gate="open", lines=["新稿"])),
    ]
    stream = private(chat)
    stream.live.pro = AsyncMock()
    stream.live.draft = ["前一轮没发完"]
    stream.receive(msg(ctrl))
    await stream.live.front
    assert stream.outputs == ["新稿"] and not ctrl.store.open_threads("a")
    assert not json.loads(chat.llm.complete.call_args.args[0][-1]["content"])["draft"]
    stream.live.pro.complete.assert_not_called()
    await stream.live.close()
