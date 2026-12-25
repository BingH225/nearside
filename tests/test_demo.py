"""Same-origin, fresh-state round trips. No provider, personal data directory or external network."""
import tempfile
from time import time

import pytest
from aiohttp import ClientSession, CookieJar
from aiohttp.test_utils import TestServer

from app.clone.store import AssistantStore
from app.clone.visitor_store import VisitorStore
from app.memory.store import MemoryStore
from app.demo import preview
from test_clone_letters import MODULUS, framing
from test_web import frame, send

PRIVATE = "/api"
CLONE = "/clone/api"


async def submit(client, path, data, code=200):
    async with client.post(path, json=data) as response:
        assert response.status == code
        if code != 204:
            return await response.json()


async def check_inner(owner, chat, reverse):
    card = {"card_id": "alpha"}

    async def post(action, **fields):
        return await submit(owner, PRIVATE + "/" + action, card | fields)

    items = (await post("recall", query="餐厅"))["items"]
    ref = next(x["key"] for x in items if "桌游" in x["text"])
    choices = [[], [{"key": ref, "query": "餐厅"}]]
    for use in reversed(choices) if reverse else choices:
        response = await post("recall", use=use, question="怎么选餐厅？")
        assert ("桌游" in response["say"]) == bool(use)
    assert not chat.archive.recent_turns(chat.owner_id, 5)
    assert not chat._history and chat.card_id == "alpha"
    memory = chat.retriever.store
    assert all(m.recall_count == 0 for m, _ in memory.search_keywords("餐厅"))

    async with owner.ws_connect(PRIVATE + "/ws") as peer:
        ready = await frame(peer, "ready")
        assert ready["can_recall"] and ready["active_card"] == "alpha"
        assert len(ready["cards"]) == 3
        key, = memory.open_threads("alpha")
        await send(peer, f"/放下 {key}")
        for _ in range(8):
            data = await peer.receive_json(timeout=5)
            if data["type"] == "message" and data["role"] == "bot":
                assert "已放下" in data["text"]
                break
        else:
            pytest.fail("no completion receipt")
    reopened = MemoryStore(memory.path.parent.parent, chat._settings.embedding, initialize=False)
    assert not reopened.open_threads("alpha")


async def check_clone(owner, guest, clone, reverse):
    for path in ("/draft", "/rehearse", "/letters", "/writing-style"):
        await submit(guest, CLONE + path, {}, 401)
    draft = await submit(owner, CLONE + "/draft", {"scene": "一起去吗？", "intent": "下回一起"})
    assert len(set(draft["replies"])) == 4
    arms = await submit(owner, CLONE + "/rehearse", {
        "scene": "能公开转发吗？", "example": {"scene": "能私下转发吗？", "reply": "我先看一下"}})
    assert len(set(arms["replies"])) == 2
    assert not clone.history and not clone.archive.recent_dialogue(5)
    cfg = clone.settings

    def style():
        return AssistantStore(cfg.data_dir, cfg.assistant.timezone).draft_style()

    def letters():
        return VisitorStore(cfg.data_dir, cfg.assistant.timezone, cfg.visitors).letter_count(time())

    assert style()["count"] == 0
    delta = [.25 if reverse else -.25] + [0] * 8
    await submit(owner, CLONE + "/writing-style", {"revision": 0, "delta": delta})
    assert style()["weights"] == delta
    await submit(owner, CLONE + "/writing-style", {"revision": 0, "delta": None}, 409)
    await submit(owner, CLONE + "/writing-style", {"revision": 1, "delta": None})
    assert style() == {"revision": 2, "count": 0, "weights": []}

    inbox, letter = CLONE + "/letters", CLONE + "/visitor/letter"
    assert (await submit(owner, inbox, {"enable": MODULUS}))["active"]
    visitor = await submit(guest, CLONE + "/visitor/session", {})
    packet = {"visitor_id": visitor["visitor_id"], "envelope": framing()}
    for _ in range(2):
        assert (await submit(guest, letter, packet))["remaining"] == 29
    assert letters() == 1
    box = await (await owner.get(inbox)).json()
    assert box["total"] == 1 and "envelope" not in str(box)
    if reverse:
        await submit(guest, letter, {"visitor_id": packet["visitor_id"], "withdraw": True})
    else:
        item = box["letters"][0]["id"]
        assert (await submit(owner, inbox, {"read": item}))["envelope"] == framing()
        await submit(owner, inbox, {"remove": item})
    assert letters() == 0 and not clone.history


async def test_preview_accepts_symlinked_temp_directory(tmp_path, monkeypatch):
    target = tmp_path / "real"
    target.mkdir()
    alias = tmp_path / "linked"
    alias.symlink_to(target, target_is_directory=True)
    monkeypatch.setattr(tempfile, "tempdir", str(alias))

    with preview() as (_, _, clone):
        assert clone.settings.data_dir.parent.parent == target.resolve()


@pytest.mark.parametrize("trial", range(4))
async def test_real_routes_in_four_clean_environments(trial):
    with preview() as (app, chat, clone):
        root = clone.settings.data_dir.parent
        async with TestServer(app) as server:
            base = str(server.make_url("/"))
            async with (ClientSession(base, cookie_jar=CookieJar(unsafe=True)) as owner,
                        ClientSession(base, cookie_jar=CookieJar(unsafe=True)) as visitor):
                assert "本机演示" in await (await owner.get("/")).text()
                assert (await owner.get("/", headers={"Host": "other.invalid"})).status == 403
                order = (CLONE, PRIVATE) if trial % 2 else (PRIVATE, CLONE)
                for path in order:
                    response = await owner.get(path + "/me")
                    assert (await response.json())["password"] is False
                    assert response.cookies
                    if path == PRIVATE:
                        await check_inner(owner, chat, trial >= 2)
                    else:
                        await check_clone(owner, visitor, clone, trial >= 2)
                await submit(owner, order[0] + "/logout", {}, 204)
                assert (await owner.get(order[0] + "/me")).cookies
                assert not (await owner.get(order[1] + "/me")).cookies
                assert (await visitor.get(PRIVATE + "/me")).cookies
    assert not root.exists()
