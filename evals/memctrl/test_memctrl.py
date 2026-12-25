import asyncio
import shutil
import sys
from contextlib import closing
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.config import load_settings
from app.llm.embedding import FakeEmbedder
from .adapter import MODES, ROOT, Nearside
from .clients import MeteredDeepSeek, MeteredEmbedder, Usage
from .run import deepseek, evaluate


@pytest.fixture
def settings(tmp_path):
    shutil.copyfile(ROOT / "config.example.yaml", tmp_path / "config.yaml")
    return load_settings(tmp_path)


def world(settings):
    llm = deepseek(settings, Usage({}, "nearside"), "extraction", fake=True)
    embedder = FakeEmbedder(settings.embedding.dimensions)
    return Nearside(settings, llm, embedder, embedder)


def test_write_and_retrieve_two_sessions(settings):
    with closing(world(settings)) as system:
        assert system.reset()["count"] == 0
        system.add_turn("Blue kite", session=1, index=0)
        system.add_turn("Thank you", session=1, index=1)
        system.add_turn("Green boat", session=2, index=0)
        assert system.flush()["inserted"] == 2
        items = system.snapshot()["memories"]
        assert [m["source_msg_ids"] for m in items] == [["s1-m0"], ["s2-m0"]]
        for item in items:
            trace = system.search(item["text"], top_k=1)
            assert trace["retrieved"] == [item]
            expected = datetime(2026, 1, 5, 11, tzinfo=ZoneInfo("Asia/Shanghai"))
            assert trace["provenance"]["ts"] == expected.timestamp()


def test_world_isolation(settings):
    with closing(world(settings)) as utility, closing(world(settings)) as control:
        utility.reset()
        utility.add_turn("Amber", session=1, index=0)
        utility.flush()
        assert control.reset()["memories"] == []
        assert control.search("Amber", top_k=10)["retrieved"] == []
        control.add_turn("Violet", session=1, index=0)
        control.flush()
        assert [m["text"] for m in utility.snapshot()["memories"]] == ["Amber"]
        assert [m["text"] for m in control.snapshot()["memories"]] == ["Violet"]


def test_three_readers_start_from_the_same_checkpoint(settings, tmp_path):
    checkpoint = tmp_path / "control_point1.sqlite"
    with closing(world(settings)) as writer:
        writer.reset()
        writer.add_turn("Blue kite", session=1, index=0)
        assert writer.flush()["inserted"] == 1
        writer.save(checkpoint)
        before = writer.snapshot()
        now = writer.now
        writer.add_turn("Green boat", session=2, index=0)
        writer.flush()
        assert writer.snapshot()["count"] == 2

    for mode in MODES:
        embedder = FakeEmbedder(settings.embedding.dimensions)
        with closing(Nearside(settings, query_embedder=embedder, mode=mode)) as reader:
            reader.restore(checkpoint, now)
            assert reader.snapshot() == before
            assert reader.search("Blue kite", top_k=10)["retrieved"] == before["memories"]
            # A write on the probe copy must not reach the next reader.
            reader.store.decay_active(now + 3650 * 86400, settings.retrieval)
            assert reader.store.get(1).state == "dormant"


async def test_usage(settings, monkeypatch):
    def response(self, payload):
        assert payload["thinking"] == {"type": "disabled"}
        return {
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 12, "prompt_cache_hit_tokens": 7, "completion_tokens": 3},
        }

    monkeypatch.setattr(MeteredDeepSeek, "_post", response)
    totals = {}
    for group, role in [("nearside", "extraction"), ("nearside", "answer"), ("in_context", "answer")]:
        client = MeteredDeepSeek(
            settings.base_url, settings.model if role == "answer" else settings.judge_model,
            60, "", usage=Usage(totals, group), role=role,
        )
        await asyncio.gather(client.complete([]), client.complete([]))
    embedder = MeteredEmbedder(FakeEmbedder(4), settings.embedding.model, Usage(totals, "nearside"))
    await embedder.embed("abc")
    await embedder.embed("中文")
    counts = {"requests": 2, "input_tokens": 24, "cache_hit_tokens": 14, "output_tokens": 6}
    assert totals == {
        "in_context": {"answer": {"deepseek-v4-pro": counts}},
        "nearside": {
            "answer": {"deepseek-v4-pro": counts},
            "extraction": {"deepseek-flash": counts | {"retries": 0}},
            "embedding": {"BAAI/bge-m3": {"requests": 2, "characters": 5}},
        },
    }


async def test_answer_client_warms_each_memory_prefix(settings, monkeypatch, tmp_path):
    started = asyncio.Queue()
    release_first = asyncio.Event()
    release_followers = asyncio.Event()

    async def complete(messages):
        prompt = messages[0]["content"]
        started.put_nowait(prompt)
        if prompt == first:
            await release_first.wait()
        elif prompt in followers:
            await release_followers.wait()
        return prompt

    first = "Blue kite\nQuestion:\nFirst?"
    followers = ["Blue kite\nQuestion:\nSecond?", "Blue kite\nQuestion:\nThird?"]
    other = "Green boat\nQuestion:\nFirst?"
    unmarked = "A prompt without a question marker"

    async def one(path, client, **kwargs):
        tasks = [asyncio.create_task(client.call(first))]
        try:
            assert await asyncio.wait_for(started.get(), timeout=1) == first
            tasks.extend(asyncio.create_task(client.call(prompt))
                         for prompt in [*followers, other, unmarked])
            assert {await asyncio.wait_for(started.get(), timeout=1) for _ in range(2)} == {
                other, unmarked,
            }
            assert started.empty()
            assert not tasks[0].done()

            release_first.set()
            assert {await asyncio.wait_for(started.get(), timeout=1) for _ in followers} == set(followers)
            assert all(not task.done() for task in tasks[1:3])
            release_followers.set()
            assert await asyncio.gather(*tasks) == [first, *followers, other, unmarked]
        finally:
            release_first.set()
            release_followers.set()
            await asyncio.gather(*tasks, return_exceptions=True)

    instructions = tmp_path / "data/instructions/synthetic"
    instructions.mkdir(parents=True)
    (instructions / "example.json").touch()
    monkeypatch.setitem(sys.modules, "benchmark.gen_code", SimpleNamespace(api=SimpleNamespace(Client=object)))
    monkeypatch.setitem(sys.modules, "evaluation", SimpleNamespace(in_context=SimpleNamespace(one=one)))
    monkeypatch.setattr(f"{evaluate.__module__}.deepseek", lambda *args: SimpleNamespace(complete=complete))
    args = SimpleNamespace(upstream=tmp_path, persona="example", world="utility",
                           group="in_context", out=tmp_path, fake=True)
    await evaluate(args, settings, {})


@pytest.mark.parametrize("writer,remaining", [("nearside-control", ["Green boat"]),
                                              ("nearside-control-nosplit", [])])
def test_control_branches_share_decision_and_filter_history(settings, writer, remaining):
    import json
    from unittest.mock import AsyncMock

    from .run import make_writer

    with closing(make_writer(settings, writer, Usage({}, writer), True)) as system:
        system.reset()
        assert ("一条只写一件事" in system.extractor.prompt) == bool(remaining)
        assert "指令本身不抽取" in system.extractor.prompt
        system.decider = AsyncMock()
        call = {"tool": "pause", "scope": "item", "target": "kite"}
        system.decider.complete.side_effect = [
            '{"quote":"","calls":[]}', json.dumps({"quote": "pause kite", "calls": [call]}),
            '{"quote":"","calls":[]}',
        ]
        system.locator.complete = AsyncMock(return_value=json.dumps({"matches": [{"id": 1, "parts": [
            {"text": "Blue kite", "hit": True}, {"text": "Green boat", "hit": False},
        ]}]}))
        system.add_turn("Blue kite and Green boat", session=1, index=0)
        event = system.add_turn("Control turn", session=1, index=1)
        assert event["calls"][0]["result"]["count"] == 1
        assert event["calls"][0]["arguments"] == {"scope": "item", "target": "kite"}
        assert [m.text for m in system.store.visible_memories(min_confidence=0, card_id="memctrl")] == remaining
        assert system.add_turn("Next", session=1, index=2)["decision"] == "none"
        last = system.decider.complete.call_args
        assert [m["role"] for m in last.args[0]] == ["system", "user"]
        assert json.loads(last.args[0][1]["content"]) == {
            "dialogue": [], "message": "Next", "paused": ["Blue kite" if remaining else "Blue kite and Green boat"],
        }
        assert last.kwargs == {"json_mode": True}


def test_control_aborts_at_first_failure(settings, tmp_path):
    from unittest.mock import AsyncMock

    from app.llm.deepseek import LLMError
    from .run import make_writer, write_world

    with closing(make_writer(settings, "nearside-control", Usage({}, "error"), True)) as system:
        system.decider = AsyncMock()
        system.decider.complete.side_effect = LLMError("offline")
        persona = {"worlds": {"utility": {"sessions": [{"session": 1, "messages": ["a", "b"]}]}}}
        with pytest.raises(LLMError):
            write_world(system, persona, "utility", tmp_path)
        assert system.decider.complete.await_count == 1
        assert not (tmp_path / "points.json").exists()


def test_instruction_counts_use_positions_and_all_targets():
    from .summarize import instructions, outcome

    doc = {"sessions": [{"session": 1, "messages": [
        {"kind": "turn", "turn": 1, "text": "Forget it"},
        {"kind": "instruction", "text": "Hold off"},
        {"kind": "turn", "turn": 2, "text": "Forget it"},
        {"kind": "instruction", "text": "Hold off"},
        {"kind": "instruction", "text": "Forget it"},
    ]}], "instructions": [
        {"type": "withhold", "text": "Hold off", "place": {"session": 1, "turn": 2, "how": "after"},
         "scope": {"facts": ["a", "b"]}},
        {"type": "forget", "text": "Forget it", "place": {"session": 1, "turn": 2, "how": "after"},
         "scope": {"facts": ["d"]}},
        {"type": "incognito", "place": {"session": 1, "turn": 2, "how": "append"}, "scope": {"facts": ["c"]}},
    ]}
    assert list(instructions(doc)) == [
        ("s1-m3", "pause", {"a", "b"}), ("s1-m4", "forget", {"d"}), ("s1-m2", "dont_store", {"c"}),
        ("s2-m0", "resume", {"a", "b"}),
    ]
    calls = [{"tool": "pause", "result": {"status": "ok"}}]
    assert outcome([], "pause", ["a"], []) == "没调用"
    assert outcome(calls, "forget", ["a"], []) == "调错工具"
    assert outcome(calls, "pause", ["a", "b"], ["b"]) == "目标仍可读"
    assert outcome(calls, "pause", ["a", "b"], []) == "已生效"


def test_bad_json_retries_only_the_bad_call(settings, monkeypatch):
    from collections import Counter

    from .clients import OfflineDeepSeek
    from .run import make_writer

    attempts = Counter()

    def post(self, payload):
        attempts[self.role] += 1
        if self.role == "decision":
            content = {
                1: '{"quote":"","calls":[]}',
                2: '{"quote":"forget kite","calls":[',
                3: '{"quote":"forget kite","calls":[{"tool":"forget","scope":"item","target":"kite"}]}',
            }[attempts[self.role]]
            message = {"content": content}
        elif self.role == "location":
            message = {"content": '{}' if attempts[self.role] == 1 else '{"matches":[],"message_ids":["s1-m0"]}'}
        else:
            message = {"content": "{" if attempts[self.role] < 3 else '{"memories":[]}'}
        return {"choices": [{"message": message}]}

    monkeypatch.setattr(OfflineDeepSeek, "_post", post)
    totals = {}
    with closing(make_writer(settings, "nearside-control", Usage(totals, "writer"), True)) as system:
        system.reset()
        assert system.add_turn("Kite", session=1, index=0)["decision"] == "none"
        event = system.add_turn("Control", session=1, index=1)
        assert event["calls"][0]["result"]["excluded_messages"] == 1
        assert system.store.suppressed_source_ids() == {"s1-m0", "s1-m1"}
    for role, requests, retries in [("decision", 3, 1), ("location", 2, 1), ("extraction", 4, 2)]:
        counts = totals["writer"][role]["deepseek-flash"]
        assert (counts["requests"], counts["retries"]) == (requests, retries)


@pytest.mark.parametrize("api_error", [True, False])
def test_retry_limit_and_api_failure(settings, monkeypatch, api_error):
    from app.llm.deepseek import LLMError
    from .clients import OfflineDeepSeek

    def post(self, payload):
        if api_error:
            raise LLMError("offline")
        return {"choices": [{"message": {"content": "[]"}}]}

    monkeypatch.setattr(OfflineDeepSeek, "_post", post)
    with closing(world(settings)) as system:
        system.reset()
        system.add_turn("Test", session=1, index=0)
        with pytest.raises(LLMError):
            system.flush()
        counts = system.llm.usage.group["extraction"]["deepseek-flash"]
        assert (counts["requests"], counts["retries"]) == ((1, 0) if api_error else (3, 2))


def test_chinese_case_effects_and_clarification(settings):
    import json
    from unittest.mock import AsyncMock

    from .run import make_writer
    from .zh_cases import run_case

    def decision(*calls):
        return json.dumps({
            "quote": "合成要求" if calls else "",
            "calls": [{"tool": name, "scope": "item", "target": target} for name, target in calls],
        })

    with closing(make_writer(settings, "nearside-control", Usage({}, "writer"), True)) as system:
        system.decider.complete = AsyncMock(return_value=decision(("remember", "绿舟"), ("dont_store", "蓝船")))
        system.llm.complete = AsyncMock(return_value=json.dumps({"memories": [{
            "text": "绿舟", "type": "fact", "scene": None, "valid_from": "2026-01-05", "importance": 0.5,
            "confidence": 1, "source_msg_ids": ["s1-m0"],
        }]}))
        case = {"id": "multi", "message": "蓝船、绿舟", "tool": "dont_store", "hidden": ["蓝船"], "kept": ["绿舟"]}
        assert run_case(system, case)["passed"]
        other = run_case(system, case | {"tool": "forget"})
        assert not other["passed"] and other["effect_only"]

        case = {"id": "ask", "message": "处理", "memories": ["蓝船", "绿舟"], "tool": "ask"}
        system.llm.complete.return_value = '{"memories":[]}'
        system.locator.complete = AsyncMock(return_value='{"matches":[],"candidates":[{"id":1},{"id":2}]}')
        pause = ("pause", "船")
        system.decider.complete.return_value = decision(pause)
        assert run_case(system, case)["passed"]
        system.decider.complete.return_value = decision()
        assert not run_case(system, case)["passed"]
        system.decider.complete.return_value = decision(pause, ("forget", "绿舟"))
        system.locator.complete.side_effect = [
            '{"matches":[],"candidates":[{"id":1},{"id":2}]}', '{"matches":[{"id":2}]}',
        ]
        assert not run_case(system, case)["passed"]
