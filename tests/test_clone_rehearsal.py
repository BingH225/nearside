import asyncio
import json

import pytest

from app.llm.deepseek import Completion
from test_clone import clone_dir
from test_clone_assistant import Script, call, conversation, tools
from test_clone_web import cookie_header, password_hash, running

SCENE = "朋友又问，你愿意把这版发到群里吗？"
SAMPLE = {"scene": "我可以先看看吗？", "reply": "只给你看初稿。"}
PATH = "/api/rehearse"


async def test_only_owner_can_practice_without_leaking_history_or_editing_the_agent(clone_dir, password_hash):
    model = Script(Completion("独立答"), Completion("对照"), Completion("参考答"))
    chat = conversation(clone_dir, model)
    async with running(chat, password_hash) as (service, client):
        owner = cookie_header(service.auth.issue())
        for headers in ({}, {"Cookie": "pa_clone_visitor_session=fake"}):
            assert (await client.post(PATH, headers=headers, json={"scene": SCENE})).status == 401
        assert (await client.post(PATH, headers=owner | {"Origin": "https://another.test"},
                                  json={"scene": SCENE})).status == 403
        assert not model.requests
        await chat.local_reply("本人的私聊流水不该出现在对照里")
        # The scripted first response belonged to normal chat.
        model.script.append(Completion("另一个回答"))
        history = list(chat.history)
        before = list(chat.archive.pending_records({}))
        initial = await client.post(PATH, headers=owner, json={"scene": SCENE})
        assert initial.headers["Cache-Control"] == "no-store"
        assert await initial.json() == {"replies": ["对照"]}
        paired = await client.post(PATH, headers=owner, json={"scene": SCENE, "example": SAMPLE})
        assert await paired.json() == {"replies": ["参考答", "另一个回答"]}
        cold, control, assisted = [request for request, _ in model.requests[1:]]
        assert cold == control
        assert all(not offered for _, offered in model.requests[1:])
        assert all("私聊流水" not in str(prompt) for prompt in (cold, control, assisted))
        assert SAMPLE["reply"] not in str(control)
        assert control[:-1] == assisted[:-1]
        assert json.loads(control[-1]["content"]) == {"来信": SCENE}
        assert json.loads(assisted[-1]["content"])["上题示范"]["本人回复"] == SAMPLE["reply"]
        assert list(chat.history) == history
        assert list(chat.archive.pending_records({})) == before
        assert not chat.store.active()


async def test_trial_rejects_answer_leakage_and_never_executes_tools(clone_dir, password_hash):
    model = Script(tools(call("create_reminder", time="2028-01-01T09:00", content="should not run")))
    chat = conversation(clone_dir, model)
    async with running(chat, password_hash) as (service, client):
        owner = cookie_header(service.auth.issue())
        for data in (
            {"scene": SCENE, "reply": "不得偷看"}, {"scene": " "}, {"scene": "x" * 601},
            {"scene": " A 测试 ！", "example": {"scene": "ａ测试", "reply": "原答"}},
            {"scene": SCENE, "example": {"scene": SCENE}}, {"scene": SCENE, "example": 1},
            {"scene": SCENE, "example": {**SAMPLE, "role": "owner"}}, [],
        ):
            result = await client.post(PATH, headers=owner, json=data)
            assert result.status == 400
        assert not model.requests
        result = await client.post(PATH, headers=owner, json={"scene": SCENE})
        assert result.status == 502 and not chat.store.active()
        assert not chat.history and not list(chat.archive.pending_records({}))


async def test_trial_is_bounded_and_rechecks_auth_before_returning(clone_dir, password_hash):
    started, finish = asyncio.Event(), asyncio.Event()

    class Waiting:
        async def complete_turn(self, messages, *, tools):
            started.set()
            await finish.wait()
            return Completion("private candidate")

    async with running(conversation(clone_dir, Waiting()), password_hash) as (service, client):
        owner = cookie_header(service.auth.issue())
        async with asyncio.timeout(4):
            first = asyncio.create_task(client.post(PATH, headers=owner, json={"scene": SCENE}))
            await started.wait()
            assert (await client.post(PATH, headers=owner, json={"scene": SCENE})).status == 429
            await client.post("/api/logout", headers=owner)
            finish.set()
            result = await first
            assert result.status == 401 and "private candidate" not in await result.text()
