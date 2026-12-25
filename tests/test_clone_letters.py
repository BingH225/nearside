"""HTTP and data boundaries. Synthetic framing only here, real Web Crypto in letters.test.mjs."""

import asyncio
import base64
import hashlib
import json

import pytest

from app.clone.store import assistant_connection
from app.clone.visitor_store import LETTER_LIFETIME, VISITOR_ARCHIVE, VisitorError
from app.llm.deepseek import Completion
from test_clone import change_config, clone_dir
from test_clone_assistant import Clock, Script, conversation
from test_clone_visitors import advance, error, headers, read, running, send, start, visitor_dir
from test_clone_web import cookie_header, login, password_hash


def b64(value):
    return base64.urlsafe_b64encode(value).decode().strip("=")


# The server can recognize framing but can't authenticate the encrypted content.
MODULUS = b64(bytes([223]) * 384)
OTHER = b64(bytes([197]) * 384)
INBOX = "/api/letters"
POST = "/api/visitor/letter"


def framing(n=MODULUS, fill=67):
    jwk = f'{{"e":"AQAB","kty":"RSA","n":"{n}"}}'
    kid = b64(hashlib.sha256(jwk.encode()).digest())
    header = f'{{"alg":"RSA-OAEP-256","enc":"A256GCM","kid":"{kid}"}}'
    return ".".join([b64(header.encode()), *(b64(bytes([fill])*length) for length in (384, 12, 2048, 16))])


async def owner_action(client, owner, data):
    response = await client.post(INBOX, headers=owner, json=data)
    assert response.status == 200 and response.headers["Cache-Control"] == "no-store"
    return await response.json()


async def test_explicit_opt_in_and_separate_endpoints(visitor_dir, password_hash, caplog):
    clock, model = Clock(), Script(Completion("普通回答"))
    conv = conversation(visitor_dir, model, clock)
    caplog.set_level("INFO")
    async with running(conv, password_hash) as (_, client):
        guest, cookie = await start(client)
        auth = headers(cookie.value)
        assert "letter" not in guest
        await error(await client.get(INBOX, headers=auth), 401, "unauthorized")
        await error(await client.post(INBOX, headers=auth, json={"enable": MODULUS}), 401, "unauthorized")
        owner = cookie_header((await login(client)).value)
        await error(await client.post(POST, headers=owner, json={}), 401, "no_session")
        await error(await client.post(
            INBOX, json={"enable": MODULUS}, headers=owner | {"Origin": "https://example.invalid"},
        ), 403, "forbidden_origin")
        for bad in (None, {}, {"enable": "a"}, {"enable": MODULUS, "d": "not-real"}, {"remove": True}):
            await error(await client.post(INBOX, headers=owner, json=bad), 400,
                        "invalid_change" if bad is not None else "invalid_letter")
        box = await owner_action(client, owner, {"enable": MODULUS})
        assert box == {"n": MODULUS, "active": True, "total": 0, "letters": []}
        resumed, _ = await start(client, cookie=cookie.value)
        assert resumed["letter"] == {"state": "open", "n": MODULUS}
        data = {"visitor_id": guest["visitor_id"], "envelope": framing()}
        for bad, status in ((data | {"text": "拒收正文"}, 400), (data | {"envelope": "不是信封"}, 409),
                            (data | {"envelope": framing(OTHER)}, 409), (data | {"envelope": "x"*6200}, 400)):
            await error(await client.post(POST, headers=auth, json=bad), status, "invalid_letter")
        for _ in range(2):
            receipt = await (await client.post(POST, headers=auth, json=data)).json()
            assert receipt == {"visitor_id": guest["visitor_id"], "remaining": 29, "letter": {"state": "submitted"}}
        assert not model.requests and not conv.visitors.store.report().visitors
        assert not (await read(client, cookie.value))["messages"]
        assert not conv.history
        advance(clock, seconds=3)
        assert (await send(client, cookie.value, "regular", "普通信道")).status == 200
        assert len(model.requests) == 1 and "普通信道" in str(model.requests[0])
        assert "普通信道" in str(conv.visitors.store.report())
        conv.visitors.store.flush_archive()
        files = list((visitor_dir / VISITOR_ARCHIVE).glob("*.jsonl"))
        assert len(files) == 1
        for surface in (str(model.requests), str(conv.visitors.store.report()), caplog.text,
                        files[0].read_text(encoding="utf8"), str(await read(client, cookie.value))):
            assert framing() not in surface and MODULUS not in surface
        box = await (await client.get(INBOX, headers=owner)).json()
        assert box["total"] == 1 and framing() not in str(box)
        assert await owner_action(client, owner, {"read": box["letters"][0]["id"]}) == {"envelope": framing()}
        assert "visitor_id" not in box["letters"][0]
        await owner_action(client, owner, {"remove": box["letters"][0]["id"]})
        assert (await start(client, cookie=cookie.value))[0]["letter"] == receipt["letter"]
        await error(await client.post(POST, headers=auth, json=data), 409, "letter_used")
        await client.post("/api/logout", headers=owner)
        await error(await client.get(INBOX, headers=owner), 401, "unauthorized")


async def test_withdrawal_rotation_and_old_session(visitor_dir, password_hash):
    clock = Clock()
    conv = conversation(visitor_dir, clock=clock)
    async with running(conv, password_hash) as (_, client):
        owner = cookie_header((await login(client)).value)
        await owner_action(client, owner, {"enable": MODULUS})
        first, cookie = await start(client)
        second, other = await start(client)
        data = {"visitor_id": first["visitor_id"], "envelope": framing()}
        assert (await client.post(POST, headers=headers(cookie.value), json=data)).status == 200
        close = {"visitor_id": first["visitor_id"], "withdraw": True}
        await error(await client.post(POST, headers=headers(other.value), json=close), 409, "session_changed")
        await error(await client.post(INBOX, headers=owner, json={"enable": OTHER}), 409, "box_busy")
        paused = await owner_action(client, owner, {"pause": MODULUS})
        assert not paused["active"] and paused["total"] == 1
        await error(await client.post(INBOX, headers=owner, json={"enable": OTHER}), 409, "box_busy")
        data["visitor_id"] = second["visitor_id"]
        await error(await client.post(POST, headers=headers(other.value), json=data), 409, "invalid_letter")
        for _ in range(2):
            response = await client.post(POST, headers=headers(cookie.value), json=close)
            assert (await response.json())["letter"] == {"state": "withdrawn"}
        assert (await owner_action(client, owner, {"enable": OTHER}))["total"] == 0
        await error(await client.post(
            INBOX, headers=owner, json={"read": paused["letters"][0]["id"]},
        ), 410, "letter_gone")
        await error(await client.post(POST, headers=headers(other.value), json=data), 409, "invalid_letter")
        advance(clock, days=2)
        await error(await client.post(POST, headers=headers(other.value), json=data), 401, "session_expired")


async def test_shared_quota_persistence_and_expiration(visitor_dir):
    change_config(visitor_dir, visitors={"daily_message_budget": 2})
    clock = Clock()
    store = conversation(visitor_dir, clock=clock).visitors.store
    t = clock().timestamp()
    store.inbox(t, {"enable": MODULUS})
    a, _ = store.start("192.0.2.1", t, None)
    b, _ = store.start("192.0.2.2", t, None)
    data = {"visitor_id": a.visitor_id, "envelope": framing()}
    await asyncio.gather(*(asyncio.to_thread(store.letter, a, data, t) for _ in range(4)))
    with pytest.raises(VisitorError, match="rate_limited"):
        store.reserve(a.visitor_id, "chat", "测试", t)
    store.reserve(b.visitor_id, "line", "测试", t)
    with pytest.raises(VisitorError, match="daily_budget_exhausted"):
        store.letter(b, data | {"visitor_id": b.visitor_id}, t+5)
    with pytest.raises(VisitorError, match="daily_budget_exhausted"):
        store.reserve(a.visitor_id, "two", "测试", t+5)
    store = conversation(visitor_dir, clock=clock).visitors.store
    assert store.inbox(t+LETTER_LIFETIME-1)["total"] == 1
    assert store.inbox(t+LETTER_LIFETIME)["total"] == 0
    with assistant_connection(visitor_dir) as db:
        assert db.execute("SELECT envelope FROM visitor_letters").fetchall() == [(None,)]
        assert db.execute("SELECT sent_count FROM visitor_sessions ORDER BY visitor_id").fetchall() == [(1,), (1,)]


def test_large_inbox_lists_metadata_for_every_unexpired_letter(visitor_dir):
    clock = Clock()
    t = clock().timestamp()
    store = conversation(visitor_dir, clock=clock).visitors.store
    store.inbox(t, {"enable": MODULUS})
    for i in range(24):
        visitor, _ = store.start(f"192.0.2.{i+1}", t, None)
        store.letter(visitor, {"visitor_id": visitor.visitor_id, "envelope": framing(fill=i)}, t+i)
    box = store.inbox(t+24)
    assert len(box["letters"]) == box["total"] == store.letter_count(t+24) == 24
    assert [item["sent_at"] for item in box["letters"]] == [t+i for i in reversed(range(24))]
    assert all(set(item) == {"id", "sent_at"} for item in box["letters"])
    first = box["letters"][-1]["id"]
    assert store.inbox(t+24, {"read": first}) == {"envelope": framing(fill=0)}
    store.expire_letters(t+LETTER_LIFETIME)
    assert store.letter_count(t+LETTER_LIFETIME) == 23
    with pytest.raises(VisitorError, match="letter_gone"):
        store.inbox(t+LETTER_LIFETIME, {"read": first})
