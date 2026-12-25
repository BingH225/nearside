import asyncio
import json
from dataclasses import replace
from time import time

import pytest

from app.config import EmbeddingSettings
from app.inner.recall import valid_recall
from app.memory.retrieve import MemoryRetriever
from app.memory.store import Memory, MemoryStore
from test_web import frame, login, setup_web, web_client

CARD = {"card_id": "inner"}
QUERY = CARD | {"query": "陶瓷"}
TURN = CARD | {"question": "我替别人挑杯子，你觉得哪只合适？", "use": []}
CHOICE = {"query": QUERY["query"], "key": "a" * 32}


@pytest.mark.parametrize("bad", [
    QUERY | {"query": " "}, QUERY | {"query": "木" * 161}, QUERY | {"query": "\ud800"},
    QUERY | {"state": "dormant"}, TURN | {"use": [CHOICE, CHOICE]},
    TURN | {"use": [CHOICE | {"key": str(i) * 32} for i in range(4)]},
    TURN | {"question": ""}, TURN | {"use": [CHOICE | {"text": "夹带内容"}]},
    TURN | {"use": [{"id": 1}]}, TURN | {"use": [], "history": []}, TURN | {"use": [None]},
])
def test_choices_are_closed_and_bounded(bad):
    assert valid_recall(QUERY) and valid_recall(TURN | {"use": [CHOICE]})
    assert not valid_recall(bad)


class Responder:
    def __init__(self):
        self.prompts = []
        self.started, self.done = asyncio.Event(), asyncio.Event()
        self.done.set()

    async def complete(self, messages, *, json_mode=True):
        assert json_mode
        self.prompts.append(messages)
        self.started.set()
        await self.done.wait()
        return json.dumps({"say": "试答", "tool_calls": ["unused"]})


@pytest.fixture
def private(setup_web):
    settings, password, chat, _ = setup_web
    settings = replace(settings, web=replace(settings.web, secure_cookie=False))
    store = MemoryStore(settings.data_dir, EmbeddingSettings(dimensions=2))
    chat.retriever = MemoryRetriever(settings, store, None)
    chat.llm = Responder()
    chat._history.append(({"m"}, "其他私聊不可见"))
    now = int(time())

    def add(text, **kw):
        return store.insert(replace(Memory(text, "preference", now - 60), **kw), (1, 0))

    a = add("本人喜欢白陶瓷", source_msg_ids=("a",))
    b = add("朋友喜欢蓝陶瓷", source_msg_ids=("b",))
    c = add("另一个话题是木托盘")
    add("陶瓷低置信", confidence=.2)
    add("陶瓷很旧", valid_from=now - 86400 * 500)
    add("陶瓷已失效", invalid_at=now - 5)
    add("陶瓷尚未生效", valid_from=now + 86400)
    add("陶瓷跨角色", scope_card_id="secret")
    add("陶瓷金丝雀", is_canary=True)
    add("陶瓷休眠", state="dormant")
    add("陶瓷很长" * 201)
    add("陶瓷同来源", source_msg_ids=("old",))
    old = add("陶瓷待撤回", source_msg_ids=("old",))
    store.remove_memory(old, "tombstone", now, ())
    return settings, password, chat, store, (a, b, c)


async def test_owner_can_compare_with_or_without_only_the_reviewed_items(private, caplog):
    settings, password, chat, store, ids = private
    before = list(map(store.get, ids))
    async with web_client(settings, chat) as client:
        async def post(body):
            return await client.post("/api/recall", json=body)

        assert (await post(QUERY)).status == 401
        await login(client, password)
        async with client.ws_connect("/api/ws") as ws:
            assert (await frame(ws, "ready"))["can_recall"]
        assert (await client.post("/api/recall", json=QUERY, headers={"Origin": "https://invalid.test"})).status == 403
        assert (await post(QUERY | {"card_id": "secret"})).status == 409
        assert (await post(QUERY | {"query": ""})).status == 400
        result = await post(QUERY)
        assert result.headers["Cache-Control"] == "no-store"
        choices = (await result.json())["items"]
        assert all(c.keys() == {"key", "text"} for c in choices)
        assert {c["text"] for c in choices} == {m.text for m in before[:2]}
        friend = next(c for c in choices if "朋友" in c["text"])
        tray, = (await (await post(CARD | {"query": "托盘"})).json())["items"]
        assert (await post(TURN | {"use": [CHOICE]})).status == 409
        assert (await post(TURN | {"use": [{"query": "托盘", "key": friend["key"]}]})).status == 409
        assert not chat.llm.prompts
        picked = [{"query": "陶瓷", "key": friend["key"]}, {"query": "托盘", "key": tray["key"]}]
        for use in (picked, []):
            response = await post(TURN | {"use": use})
            assert response.status == 200 and await response.json() == {"say": "试答"}
        with_selected, without = chat.llm.prompts
        for packet, references in ((with_selected, [friend["text"], tray["text"]]), (without, [])):
            assert json.loads(packet[-1]["content"]) == {"question": TURN["question"], "references": references}
            assert "其他私聊不可见" not in str(packet) and before[0].text not in str(packet)
        assert friend["text"] not in str(without) and friend["text"] not in caplog.text
    assert list(map(store.get, ids)) == before
    assert len(chat._history) == 1 and not chat.archive.recent_turns(chat.owner_id, 5)


@pytest.mark.parametrize("mode", ["before", "after", "logout"])
async def test_revocation_blocks_a_stale_answer(private, mode):
    settings, password, chat, store, ids = private
    async with web_client(settings, chat) as client:
        await login(client, password)
        chosen, = (await (await client.post("/api/recall", json=CARD | {"query": "托盘"})).json())["items"]
        turn = TURN | {"use": [{"query": "托盘", "key": chosen["key"]}]}
        if mode == "before":
            store.remove_memory(ids[2], "trash", int(time()), ())
            assert (await client.post("/api/recall", json=turn)).status == 409
            assert not chat.llm.prompts
            return
        chat.llm.done.clear()
        pending = asyncio.create_task(client.post("/api/recall", json=turn))
        try:
            await asyncio.wait_for(chat.llm.started.wait(), 3)
            assert (await client.post("/api/recall", json=QUERY)).status == 429
            if mode == "after":
                store.remove_memory(ids[2], "tombstone", int(time()), ())
            else:
                await client.post("/api/logout")
        finally:
            chat.llm.done.set()
        response = await pending
        assert response.status == (401 if mode == "logout" else 409)
        assert "say" not in await response.json()
