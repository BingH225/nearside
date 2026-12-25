import asyncio
import socket
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from datetime import date

import pytest
from aiohttp import ClientConnectionError, ClientSession, WSServerHandshakeError, WSMsgType
from aiohttp.test_utils import TestClient, TestServer

from app.clone.archive import WEB_SENDER, CloneRecord
from app.clone.cli import serve
from app.clone.scheduler import AssistantScheduler
from app.clone.store import SentNotification
from app.clone.web import CARD_ID, COOKIE_NAME, CloneWeb
from app.llm.deepseek import Completion
from app.web.auth import WebAuth, hash_password
from test_clone import ACCOUNT, OWNER, STRANGER, change_config, clone_dir
from test_clone_assistant import (
    DAY, BrokenSummary, Clock, Delivery, Script, archived, call, conversation, inbound, schedule, tools,
)


PASSWORD = "synthetic web password"
SESSION_SECRET = "synthetic-clone-session-secret-for-tests"


@pytest.fixture(scope="module")
def password_hash():
    return hash_password(PASSWORD)


@asynccontextmanager
async def running(conv, password_hash):
    service = CloneWeb(conv, WebAuth(password_hash, SESSION_SECRET))
    async with TestClient(TestServer(service.create_app())) as client:
        yield service, client


def cookie_header(value):
    return {"Cookie": f"{COOKIE_NAME}={value}"}


async def login(client):
    async with client.post("/api/login", json={"password": PASSWORD}) as response:
        assert response.status == 200
        assert (await response.json())["password"] is True
        return response.cookies[COOKIE_NAME]


async def connect(client, value):
    peer = await client.ws_connect("/api/ws", headers=cookie_header(value))
    assert (await receive(peer, "ready"))["active_card"] == CARD_ID
    return peer


async def receive(peer, kind):
    async with asyncio.timeout(3):
        while True:
            frame = await peer.receive_json()
            if frame["type"] == kind:
                return frame
            assert frame["type"] != "error", frame


async def history(peer, **fields):
    await peer.send_json({"type": "history", "card_id": CARD_ID, **fields})
    return await receive(peer, "history")


async def assert_closed(peer):
    frame = await peer.receive(timeout=3)
    assert frame.type == WSMsgType.CLOSE and frame.data == 4401


async def assert_no_push(peer):
    await peer.send_json({"type": "ping"})
    assert await peer.receive_json(timeout=3) == {"type": "pong"}


async def test_passwordless_owner_session(clone_dir):
    async with running(conversation(clone_dir), "") as (service, client):
        for response in (
            await client.get("/api/me", headers={"Host": "192.168.1.5:8080"}),
            await client.post("/api/login", json={"password": ""}),
        ):
            assert response.status == 401 and not response.cookies
            assert (await response.json())["error"]["code"] == "password_required"

        response = await client.get("/api/me")
        assert await response.json() == {"user": service.user, "password": False}
        cookie = response.cookies[COOKIE_NAME]
        assert cookie["path"] == "/clone/"
        async with await connect(client, cookie.value) as peer:
            await assert_no_push(peer)


async def test_web_login_cookie_revocation_and_origin(clone_dir, password_hash):
    conv = conversation(clone_dir)
    async with running(conv, password_hash) as (service, client):
        assert (await client.get("/")).status == 404
        assert (await client.get("/api/me")).status == 401
        assert (await client.post("/api/login", json={"password": "incorrect"})).status == 401
        assert (await client.post("/api/login", json={"password": PASSWORD}, headers={
            "Origin": "http://other.test",
        })).status == 403
        async with client.ws_connect("/api/ws") as anon:
            await assert_closed(anon)

        cookie = await login(client)
        assert cookie["path"] == "/clone/"
        assert cookie["httponly"] and cookie["secure"] and cookie["samesite"] == "Strict"
        headers = cookie_header(cookie.value)
        assert await (await client.get("/api/me", headers=headers)).json() == {"user": service.user, "password": True}
        with pytest.raises(WSServerHandshakeError) as wrong_origin:
            await client.ws_connect("/api/ws", headers=headers | {"Origin": "http://other.test"})
        assert wrong_origin.value.status == 403
        forged = cookie_header(cookie.value + "a")
        assert (await client.get("/api/me", headers=forged)).status == 401
        async with client.ws_connect("/api/ws", headers=forged) as invalid:
            await assert_closed(invalid)

        async with AsyncExitStack() as stack:
            first = await stack.enter_async_context(client.ws_connect("/api/ws", headers=headers))
            second = await stack.enter_async_context(client.ws_connect("/api/ws", headers=headers))
            ready = await receive(first, "ready")
            assert ready["cards"] == [{"id": CARD_ID, "name": "测试分身"}]
            assert ready["active_card"] == CARD_ID and ready["bot_online"] is True
            await receive(second, "ready")
            await first.send_json({"type": "switch_card", "card_id": "inner"})
            assert (await receive(first, "error"))["code"] == "card_switch_unavailable"
            await assert_no_push(first)
            async with client.post("/api/logout", headers=headers) as response:
                assert response.status == 204
                assert response.cookies[COOKIE_NAME]["path"] == "/clone/"
                assert response.cookies[COOKIE_NAME]["max-age"] == "0"
            await assert_closed(first)
            await assert_closed(second)
        assert (await client.get("/api/me", headers=headers)).status == 401
        async with client.ws_connect("/api/ws", headers=headers) as revoked:
            await assert_closed(revoked)

        expired = await login(client)
        async with await connect(client, expired.value) as live:
            service.auth.sessions[service.auth.verify(expired.value)] = 0
            await live.send_json({"type": "ping"})
            await assert_closed(live)
        expired_headers = cookie_header(expired.value)
        assert (await client.get("/api/me", headers=expired_headers)).status == 401
        async with client.ws_connect("/api/ws", headers=expired_headers) as invalid:
            await assert_closed(invalid)


async def test_web_owner_tools_share_qq_context_and_retry_after_restart(clone_dir, password_hash, caplog):
    clock = Clock()
    original = conversation(clone_dir, Script(Completion("QQ 回复")), clock)
    await original.respond_batch((inbound(clock, "QQ 问候"),), reply_sender_id=str(ACCOUNT))
    llm = Script(
        tools(call("create_reminder", time=f"{DAY}T09:00:00+08:00", content="测试提醒")),
        Completion("已记下网页提醒"),
    )
    conv = conversation(clone_dir, llm, clock, restore_history=True)
    async with running(conv, password_hash) as (_, client):
        async with await connect(client, (await login(client)).value) as peer:
            await peer.send_json({
                "type": "send", "client_id": "web-request", "text": "私聊测试文本请提醒我",
                "bot": "inner", "platform": "qq", "sender_id": str(STRANGER), "chat_type": "group",
                "card_id": "inner", "is_self": True, "role": "friend", "tools": [],
                "tool_calls": [{"name": "cancel_reminder", "arguments": {"id": 1}}],
            })
            ack = await receive(peer, "ack")
            assert ack["client_id"] == "web-request"
            assert (await receive(peer, "message"))["role"] == "user"
            assert (await receive(peer, "message"))["text"] == "已记下网页提醒"
            assert [item["text"] for item in (await history(peer))["messages"]] == [
                "QQ 问候", "QQ 回复", "私聊测试文本请提醒我", "已记下网页提醒",
            ]
    assert [item.content for item in conv.store.active()] == ["测试提醒"]
    web_records = [item for item in archived(conv) if item.platform == "web"]
    assert [(item.sender_id, item.kind, item.bot, item.chat_type) for item in web_records] == [
        (str(OWNER), "chat", "clone", "private"), (WEB_SENDER, "tool_call", "clone", "private"),
        (WEB_SENDER, "tool_result", "clone", "private"), (WEB_SENDER, "chat", "clone", "private"),
    ]
    assert "QQ 问候" in [item["content"] for item in llm.requests[0][0]]

    restored_llm = Script(Completion("再聊"))
    restored = conversation(clone_dir, restored_llm, clock, restore_history=True)
    async with running(restored, password_hash) as (_, client):
        async with await connect(client, (await login(client)).value) as peer:
            await peer.send_json({"type": "send", "client_id": "web-request", "text": "不要重复执行"})
            assert await receive(peer, "ack") == ack
            assert not restored_llm.requests
            assert len((await history(peer))["messages"]) == 4
            await restored.respond_batch((inbound(clock, "下一条 QQ", "82"),), reply_sender_id=str(ACCOUNT))
            assert any(item.get("tool_call_id") == "call_1" for item in restored_llm.requests[0][0])
    assert "私聊测试文本请提醒我" not in caplog.text


async def test_web_history_pages_only_include_clone_private_chat_and_notifications(clone_dir, password_hash):
    conv = conversation(clone_dir)
    timestamp = int(conv.clock().timestamp())
    valid = [CloneRecord(
        "clone", "qq" if index % 2 else "web", "private", str(OWNER), str(index), f"测试 {index}",
        timestamp + index, False,
    ) for index in range(53)]
    valid += [
        CloneRecord("clone", "qq", "private", str(ACCOUNT), "r", "QQ 提醒", timestamp + 53, True, kind="reminder"),
        CloneRecord("clone", "web", "private", WEB_SENDER, "s", "网页摘要", timestamp + 54, True, kind="daily_summary"),
    ]
    base = valid[-1]
    hidden = [
        replace(base, bot="inner"), replace(base, chat_type="group"), replace(base, platform="cli"),
        replace(base, is_self=False, sender_id=str(STRANGER), kind="chat"),
        replace(base, sender_id=str(STRANGER)), replace(base, kind="tool_call"), replace(base, kind="tool_result"),
    ]
    for record in valid:
        conv.archive.append(record)
    for index, record in enumerate(hidden):
        conv.archive.append(replace(record, message_id=f"hidden-{index}", text="不可见"))
    async with running(conv, password_hash) as (_, client):
        async with await connect(client, (await login(client)).value) as peer:
            tail = await history(peer)
            assert tail["has_more"] is True and len(tail["messages"]) == 50
            head = await history(peer, before=tail["messages"][0]["id"])
            assert head["has_more"] is False and len(head["messages"]) == 5
            assert [item["id"] for item in head["messages"] + tail["messages"]] == [
                f"{record.platform}:{record.message_id}" for record in valid
            ]
            assert tail["messages"][-1]["role"] == "bot"
            await peer.send_json({"type": "history", "card_id": "inner"})
            assert (await receive(peer, "error"))["code"] == "inactive_card"
            await peer.send_json({"type": "history", "card_id": CARD_ID, "before": "web:unknown"})
            assert (await receive(peer, "error"))["code"] == "invalid_cursor"


async def test_web_notification_prefers_web_and_persists_before_fanout(clone_dir, password_hash, monkeypatch):
    change_config(clone_dir, assistant={"summary_enabled": False})
    clock = Clock()
    conv = conversation(clone_dir, clock=clock)
    qq = Delivery(clock)
    schedule(conv, f"{DAY}T08:01:00+08:00", "网页优先")
    async with running(conv, password_hash) as (service, client):
        publish = service.publish

        def check_committed(notification):
            assert conv.store.active() == []
            assert conv.store.pending_web_notifications() == [notification]
            publish(notification)

        monkeypatch.setattr(service, "publish", check_committed)
        cookie = await login(client)
        async with await connect(client, cookie.value) as first, await connect(client, cookie.value) as second:
            clock.set(f"{DAY}T08:01:00+08:00")
            await AssistantScheduler(conv).tick(qq, web=service)
            notification = await receive(first, "message")
            assert notification == await receive(second, "message")
            assert notification["text"] == "提醒：网页优先" and not qq.messages
            assert (await history(first))["messages"][0]["id"] == notification["id"]
        assert service.connected_since is None
        schedule(conv, f"{DAY}T08:02:00+08:00", "QQ 备用")
        clock.set(f"{DAY}T08:02:00+08:00")
        await AssistantScheduler(conv).tick(qq, web=service)
        assert qq.messages == ["提醒：QQ 备用"]
        assert conv.store.active() == []


@pytest.mark.parametrize("when", ["06:10:00", "14:30:00", "22:15:00"])
async def test_web_first_open_wakes_summary_scheduler(clone_dir, password_hash, monkeypatch, when):
    clock = Clock(f"{DAY}T{when}+08:00")
    conv = conversation(clone_dir, BrokenSummary(), clock)
    schedule(conv, f"{DAY}T23:00:00+08:00", "还有一条提醒")
    monkeypatch.setattr("app.clone.scheduler.POLL_SECONDS", 60)
    async with running(conv, password_hash) as (service, client):
        worker = asyncio.create_task(AssistantScheduler(conv).run(web=service))
        try:
            await asyncio.sleep(0)
            assert not conv.store.summary_recorded(clock().date())
            async with await connect(client, (await login(client)).value) as peer:
                summary = await receive(peer, "message")
                assert summary["text"].startswith("12月01日 每日摘要\n")
                assert "23:00 还有一条提醒" in summary["text"]
                await assert_no_push(peer)
        finally:
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker


@pytest.mark.parametrize("keep_open", [True, False])
async def test_web_opens_before_six(clone_dir, password_hash, keep_open):
    clock = Clock(f"{DAY}T00:10:00+08:00")
    conv = conversation(clone_dir, BrokenSummary(), clock)
    schedule(conv, f"{DAY}T17:00:00+08:00", "当天提醒")
    scheduler = AssistantScheduler(conv)
    async with running(conv, password_hash) as (service, client):
        cookie = await login(client)
        async with await connect(client, cookie.value) as peer:
            await scheduler.tick(web=service)
            await assert_no_push(peer)
            assert not conv.store.summary_recorded(clock().date())
            if keep_open:
                clock.set(f"{DAY}T05:59:59+08:00")
                assert scheduler._poll_delay(None, service) == 1
                clock.set(f"{DAY}T06:00:00+08:00")
                await scheduler.tick(web=service)
                assert "17:00 当天提醒" in (await receive(peer, "message"))["text"]
                return
        clock.set(f"{DAY}T06:00:00+08:00")
        await scheduler.tick(web=service)
        assert not conv.store.summary_recorded(clock().date())
        clock.set(f"{DAY}T07:00:00+08:00")
        async with await connect(client, cookie.value) as peer:
            await scheduler.tick(web=service)
            assert "17:00 当天提醒" in (await receive(peer, "message"))["text"]


async def test_web_kept_open_across_midnight_summarizes_at_next_six(clone_dir, password_hash):
    change_config(clone_dir, assistant={"summary_greeting": True})
    clock = Clock(f"{DAY}T22:00:00+08:00")
    conv = conversation(clone_dir, BrokenSummary(), clock)
    schedule(conv, "2026-12-02T17:00:00+08:00", "次日提醒")
    scheduler = AssistantScheduler(conv)
    async with running(conv, password_hash) as (service, client):
        async with await connect(client, (await login(client)).value) as peer:
            await scheduler.tick(web=service)
            assert "早上好" in (await receive(peer, "message"))["text"]
            since = service.connected_since
            for when in ("00:00:00", "05:59:59"):
                clock.set(f"2026-12-02T{when}+08:00")
                await scheduler.tick(web=service)
                await assert_no_push(peer)
                assert not conv.store.summary_recorded(clock().date())
            clock.set("2026-12-02T06:00:00+08:00")
            await scheduler.tick(web=service)
            assert service.connected_since == since
            assert "17:00 次日提醒" in (await receive(peer, "message"))["text"]


@pytest.mark.parametrize("interruption", ["disconnect", "midnight", "clock_rollback"])
async def test_web_summary_rechecks_eligibility_after_render(clone_dir, password_hash, monkeypatch, interruption):
    change_config(clone_dir, assistant={"summary_greeting": True})
    clock = Clock(f"{DAY}T23:59:59+08:00")
    conv = conversation(clone_dir, BrokenSummary(), clock)
    scheduler = AssistantScheduler(conv)
    async with running(conv, password_hash) as (service, client):
        cookie = await login(client)
        async with await connect(client, cookie.value) as peer:
            async def interrupt(_summary):
                if interruption == "disconnect":
                    await peer.close()
                elif interruption == "midnight":
                    clock.set("2026-12-02T00:00:00+08:00")
                else:
                    clock.set(f"{DAY}T05:59:59+08:00")
                return "过期的摘要"

            with monkeypatch.context() as patch:
                patch.setattr(scheduler, "_render", interrupt)
                await scheduler.tick(web=service)
            assert not conv.store.summary_recorded(date.fromisoformat(DAY))
            assert not conv.store.pending_web_notifications()
            if interruption != "disconnect":
                await assert_no_push(peer)
                await scheduler.tick(web=service)
                await assert_no_push(peer)
                clock.set(f"{clock().date()}T06:00:00+08:00")

        async with await connect(client, cookie.value) as peer:
            await scheduler.tick(web=service)
            assert "早上好" in (await receive(peer, "message"))["text"]
            assert conv.store.summary_recorded(clock().date())


async def test_web_offline_catchup_summary_and_restart_after_archive_failure(clone_dir, password_hash, monkeypatch):
    change_config(clone_dir, assistant={"reminder_catchup_hours": 1})
    clock = Clock(f"{DAY}T06:00:00+08:00")
    conv = conversation(clone_dir, clock=clock)
    qq = Delivery(clock)
    qq.connected_since = None
    scheduler = AssistantScheduler(conv)
    schedule(conv, f"{DAY}T06:01:00+08:00", "早班提醒")
    schedule(conv, f"{DAY}T08:15:00+08:00", "准时补发")
    clock.set(f"{DAY}T08:40:00+08:00")
    async with running(conv, password_hash) as (service, client):
        await scheduler.tick(qq, web=service)
        assert len(conv.store.active()) == 2
        assert conv.store.pending_web_notifications() == []

        def interrupted(*args, **kwargs):
            raise OSError("synthetic archive failure")

        monkeypatch.setattr(conv.archive, "append", interrupted)
        cookie = await login(client)
        async with await connect(client, cookie.value) as peer:
            await scheduler.tick(qq, web=service)
            catchup = await receive(peer, "message")
            summary = await receive(peer, "message")
            assert catchup["text"].startswith(f"补发提醒（原定 {DAY} 08:15")
            assert "准时补发" in catchup["text"]
            assert "早班提醒" in summary["text"]
            assert len(conv.store.pending_web_notifications()) == 2
            identifiers = {catchup["id"], summary["id"]}
        async with await connect(client, cookie.value) as peer:
            await scheduler.tick(qq, web=service)
            await assert_no_push(peer)
            messages = (await history(peer))["messages"]
            assert len(messages) == 2 and {item["id"] for item in messages} == identifiers
            async with await connect(client, cookie.value) as other_tab:
                await scheduler.tick(qq, web=service)
                await assert_no_push(peer)
                await assert_no_push(other_tab)

    restored = conversation(clone_dir, clock=clock)
    async with running(restored, password_hash) as (service, client):
        async with await connect(client, (await login(client)).value) as peer:
            await AssistantScheduler(restored).tick(qq, web=service)
            await assert_no_push(peer)
            assert restored.store.pending_web_notifications() == []
            messages = (await history(peer))["messages"]
            assert len(messages) == 2 and {item["id"] for item in messages} == identifiers


async def test_web_notification_transaction_rolls_back_without_publishing(clone_dir, password_hash, monkeypatch):
    change_config(clone_dir, assistant={"summary_enabled": False})
    clock = Clock()
    conv = conversation(clone_dir, clock=clock)
    schedule(conv, f"{DAY}T08:01:00+08:00", "事务失败")
    async with running(conv, password_hash) as (service, client):
        async with await connect(client, (await login(client)).value) as peer:
            clock.set(f"{DAY}T08:01:00+08:00")

            def fail_enqueue(*args, **kwargs):
                raise RuntimeError("synthetic enqueue failure")

            scheduler = AssistantScheduler(conv)
            with monkeypatch.context() as patch:
                patch.setattr(SentNotification, "enqueue", fail_enqueue)
                with pytest.raises(RuntimeError, match="enqueue failure"):
                    await scheduler.tick(web=service)
            assert len(conv.store.active()) == 1
            assert conv.store.pending_web_notifications() == []
            await assert_no_push(peer)
            await scheduler.tick(web=service)
            assert (await receive(peer, "message"))["text"] == "提醒：事务失败"


async def test_serve_web_only_without_qq_settings(clone_dir, password_hash, monkeypatch):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    change_config(clone_dir, owner=None, onebot=None)
    change_config(clone_dir, owner={"name": "测试主人"}, onebot={"enabled": False}, web={
        "enabled": True, "port": port, "secure_cookie": False,
    })
    clock = Clock()
    conv = conversation(clone_dir, clock=clock)
    assert conv.owner_id == "owner" and conv.settings.account_id is None and conv.settings.onebot_url is None
    schedule(conv, f"{DAY}T08:01:00+08:00", "网页就绪后补发")
    clock.set(f"{DAY}T08:05:00+08:00")

    def synthetic_env(root, *keys):
        assert root == clone_dir and keys == ("WEB_PASSWORD_HASH", "WEB_SESSION_SECRET")
        return {"WEB_PASSWORD_HASH": password_hash, "WEB_SESSION_SECRET": SESSION_SECRET}

    def unexpected_qq(*args, **kwargs):
        pytest.fail("OneBot 必须保持关闭")

    monkeypatch.setattr("app.clone.web.load_file_environment", synthetic_env)
    monkeypatch.setattr("app.clone.cli.load_environment", unexpected_qq)
    monkeypatch.setattr("app.clone.cli.OneBot", unexpected_qq)
    server = asyncio.create_task(serve(conv))
    try:
        async with ClientSession(base_url=f"http://127.0.0.1:{port}") as client:
            async with asyncio.timeout(3):
                while True:
                    if server.done():
                        await server
                    try:
                        cookie = await login(client)
                        break
                    except ClientConnectionError:
                        await asyncio.sleep(0.01)
            assert not cookie["secure"]
            async with await connect(client, cookie.value) as peer:
                assert "网页就绪后补发" in (await receive(peer, "message"))["text"]
    finally:
        server.cancel()
        with pytest.raises(asyncio.CancelledError):
            await server
