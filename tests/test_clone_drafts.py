import asyncio
import json

import pytest

from app.clone.web import style_update
from app.llm.deepseek import FakeLLM
from test_clone import clone_dir
from test_clone_assistant import conversation
from test_clone_web import cookie_header, password_hash, running


DRAFT = "/api/draft"
STYLE = "/api/writing-style"
INPUT = {"scene": "一起来试下这个小玩意？", "intent": "今天忙，下次叫上我"}
OPTIONS = ["今天要忙，下次叫我。", "这次有事\n下次喊我", "今天没空，下次带我！", "今天忙，下回一起"]
DELTA = [.25, -.5, 0, 0, 0, 0, 0, 0, 0]


class Model(FakeLLM):
    def __init__(self):
        self.calls = []
        self.answer = {"replies": OPTIONS}
        self.started = asyncio.Event()
        self.finish = asyncio.Event()
        self.finish.set()

    async def complete(self, messages, *, json_mode=False, tools=()):
        if not json_mode:
            return "合成日常私聊"
        assert not tools
        self.calls.append(messages)
        self.started.set()
        await self.finish.wait()
        return json.dumps(self.answer)


async def test_private_drafts_are_stateless_and_not_available_to_visitors(clone_dir, password_hash):
    model = Model()
    chat = conversation(clone_dir, model)
    await chat.local_reply("不该从私聊取到的旧事")
    chat.profile = lambda: pytest.fail("should not read profile")
    history = list(chat.history)
    records = list(chat.archive.pending_records({}))
    async with running(chat, password_hash) as (server, client):
        owner = cookie_header(server.auth.issue())
        for endpoint in (DRAFT, STYLE):
            assert (await client.post(endpoint, json=INPUT)).status == 401
            assert (await client.post(endpoint, headers={"Cookie": "pa_clone_visitor_session=fake"}, json=INPUT)).status == 401
            assert (await client.post(endpoint, headers=owner | {"Origin": "https://other.invalid"}, json=INPUT)).status == 403
        assert (await client.get(STYLE)).status == 401
        for body in ({"scene": "只有来信"}, INPUT | {"intent": " "}, INPUT | {"example": "不能塞旧稿"},
                     INPUT | {"scene": "长" * 601}, INPUT | {"intent": "长" * 301}):
            assert (await client.post(DRAFT, json=body, headers=owner)).status == 400
        assert not model.calls
        reply = await client.post(DRAFT, json=INPUT, headers=owner)
        assert reply.status == 200 and reply.headers["Cache-Control"] == "no-store"
        assert await reply.json() == {"replies": OPTIONS}
        messages, = model.calls
        assert "不该从私聊取到的旧事" not in str(messages)
        assert json.loads(messages[-1]["content"]) == {"来信": INPUT["scene"], "本人想说": INPUT["intent"]}
        assert (await (await client.get(STYLE, headers=owner)).json())["count"] == 0
        for bad in ([], {"replies": ["重复"] * 4}, {"replies": OPTIONS[:3]}, {"replies": [None] * 4}):
            model.answer = bad
            assert (await client.post(DRAFT, json=INPUT, headers=owner)).status == 502
        assert list(chat.history) == history and list(chat.archive.pending_records({})) == records
        assert not chat.store.active()


@pytest.mark.parametrize("value", [
    [], [1]*8, ["原稿"]*9, [True] + [0]*8, [float("inf")]*9,
    [float("nan")]*9, [1.1]+[0]*8, [.5]*9, [0]*9, "来自未授权来信",
])
def test_no_free_text_or_unbounded_preference_weights(value):
    with pytest.raises(ValueError):
        style_update({"revision": 0, "delta": value})


async def test_style_lasts_three_contrasts_and_clears_without_races(clone_dir, password_hash):
    chat = conversation(clone_dir, Model())
    async with running(chat, password_hash) as (server, client):
        owner = cookie_header(server.auth.issue())

        async def change(rev, delta):
            return await client.post(STYLE, headers=owner, json={"revision": rev, "delta": delta})

        assert (await change(0, "原文")).status == 400
        races = await asyncio.gather(change(0, DELTA), change(0, DELTA))
        assert sorted(r.status for r in races) == [200, 409]
        for revision in [1, 2, 3]:
            result = await change(revision, [0, 0, .25, 0, 0, 0, 0, 0, 0])
            assert result.status == 200 and result.headers["Cache-Control"] == "no-store"
        assert conversation(clone_dir, Model()).store.draft_style() == {
            "revision": 4, "count": 3, "weights": [0, 0, .75, 0, 0, 0, 0, 0, 0],
        }
        assert await (await change(4, None)).json() == {"revision": 5, "count": 0, "weights": []}
        assert (await change(4, DELTA)).status == 409
        assert not chat.llm.calls
        assert conversation(clone_dir, Model()).store.draft_style()["count"] == 0


async def test_one_generation_at_a_time_and_no_late_return_to_expired_session(clone_dir, password_hash):
    model = Model()
    chat = conversation(clone_dir, model)
    model.finish.clear()
    async with running(chat, password_hash) as (server, client):
        cookie = server.auth.issue()
        owner = cookie_header(cookie)
        pending = asyncio.create_task(client.post(DRAFT, headers=owner, json=INPUT))
        await asyncio.wait_for(model.started.wait(), timeout=3)
        assert (await client.post(DRAFT, headers=owner, json=INPUT)).status == 429
        server.auth.revoke(server.auth.verify(cookie))
        model.finish.set()
        assert (await pending).status == 401
