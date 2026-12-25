import asyncio
import json
import smtplib
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from datetime import datetime
from functools import partial
from threading import Event
from time import time

import pytest
from websockets.asyncio.server import serve

from app.adapters import onebot
from app.adapters.onebot import OneBot, normalize
from app.config import DEFAULT_QQ_SYSTEM_TEXTS, CatchupSettings, load_settings
from app.core import archive as core_archive
from app.core.archive import DailyArchive
from app.core.messages import Message
from app.inner.conversation import Conversation, load_conversation, local_message
from app.inner.prompt import PromptBuilder
from app.llm.deepseek import FakeLLM
from app.memory.data_repository import init_data_repository, switch_card, update_card
from app.memory.retrieve import MemoryRetriever
from app.memory.store import Memory, MemoryStore
from app.persona.card import Card

OWNER = 1000000000
BOT = 1000000001


def event(message_id, text, **fields):
    return {
        "self_id": BOT, "user_id": OWNER, "time": int(time()), "post_type": "message",
        "message_type": "private", "message_id": message_id,
        "message": [{"type": "text", "data": {"text": text}}],
    } | fields


async def post(socket, *events):
    for message in events:
        await socket.send(json.dumps(message))


async def history_request(socket, count=20):
    request = json.loads(await socket.recv())
    assert request["action"] == "get_friend_msg_history"
    assert request["params"] == {"user_id": str(OWNER), "message_seq": "0", "count": count}
    return request["echo"]


async def send_history(socket, echo, *entries):
    await post(socket, {"retcode": 0, "data": {"messages": list(entries)}, "echo": echo})


async def expect_reply(socket, text, response_id, *, receipt=False):
    request = json.loads(await socket.recv())
    assert request["action"] == "send_private_msg"
    assert request["params"] == {
        "user_id": OWNER,
        "message": [{"type": "text", "data": {"text": text if receipt else f"假回复：{text}"}}],
    }
    await post(socket, {"retcode": 0, "data": {"message_id": response_id}, "echo": request["echo"]})


async def status_request(socket):
    request = json.loads(await socket.recv())
    assert request["action"] == "get_status"
    assert request["params"] == {}
    return request["echo"]


async def send_status(socket, echo, online):
    await post(socket, {"retcode": 0, "data": {"online": online, "good": True}, "echo": echo})


def archive_rows(archive):
    return [
        json.loads(line)
        for path in sorted(archive.directory.glob("*.jsonl"))
        for line in path.read_text(encoding="utf-8").splitlines()
    ]


async def wait_for_archived_reply(archive, message_id):
    while True:
        rows = archive_rows(archive)
        if any(row["message_id"] == str(message_id) for row in rows):
            return rows
        await asyncio.sleep(0.01)


@asynccontextmanager
async def fake_onebot(conversation, **options):
    sockets = asyncio.Queue()

    async def server(socket):
        sockets.put_nowait(socket)
        await socket.wait_closed()

    async with serve(server, "127.0.0.1", 0) as fake:
        port = fake.sockets[0].getsockname()[1]
        adapter = OneBot(f"ws://127.0.0.1:{port}", conversation, reconnect_seconds=0.01, **options)
        task = asyncio.create_task(adapter.run())
        try:
            async with asyncio.timeout(5):
                yield sockets
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


@pytest.fixture
def onebot_conversation(settings, card_document):
    calls = []

    class RecordingLLM(FakeLLM):
        async def complete(self, messages, *, json_mode=False):
            calls.append(messages)
            return await super().complete(messages, json_mode=json_mode)

    archive = DailyArchive(settings.data_dir, settings.archive_timezone)
    conversation = Conversation(
        settings, PromptBuilder(Card(card_document), "小舟"), RecordingLLM(), archive=archive,
    )
    return conversation, archive, calls


async def test_stop_during_session_cleanup_propagates_cancellation(onebot_conversation):
    sending = asyncio.Event()
    cleaning = asyncio.Event()

    class Disconnect:
        async def send(self, frame):
            sending.set()
            try:
                await asyncio.Future()
            finally:
                cleaning.set()
                await asyncio.Future()

        def __aiter__(self):
            return self

        async def __anext__(self):
            await sending.wait()
            raise StopAsyncIteration

    conversation, _, _ = onebot_conversation
    adapter = OneBot("ws://localhost", conversation, account_id=str(BOT))
    session = asyncio.create_task(adapter._session(Disconnect(), asyncio.Queue()))
    async with asyncio.timeout(2):
        await cleaning.wait()
        session.cancel()
        with pytest.raises(asyncio.CancelledError):
            await session


async def test_fake_onebot_filters_reconnects_and_replies(onebot_conversation):
    conversation, archive, calls = onebot_conversation
    async with fake_onebot(conversation, token="fixture-token", action_timeout_seconds=1) as sockets:
        first = await sockets.get()
        assert first.request.headers["Authorization"] == "Bearer fixture-token"
        await send_history(first, await history_request(first))
        await post(
            first,
            event(1, "其他人", user_id=999),
            event(1, "群聊", message_type="group"),
            event(1, "明确标记为自己", is_self=True),
            event(1, "小号在手机发出的事件", post_type="message_sent"),
            event(1, "bot 自己", user_id=BOT),
            event(1, "你好"),
            event("1", "重复事件"),
            event(3, "第一条之后"),
        )
        await expect_reply(first, "你好", 101)
        await expect_reply(first, "第一条之后", 103)
        await wait_for_archived_reply(archive, 103)
        await first.close()

        second = await sockets.get()
        await send_history(second, await history_request(second), event(1, "历史里已有的实时事件"))
        await post(second, event(1, "重连重复事件"), event(4, "重连之后"))
        await expect_reply(second, "重连之后", 104)
        rows = await wait_for_archived_reply(archive, 104)

    assert [call[-1]["content"] for call in calls] == ["你好", "第一条之后", "重连之后"]
    assert [row["message_id"] for row in rows] == ["1", "101", "3", "103", "4", "104"]
    outgoing = [row for row in rows if row["is_self"]]
    assert all(row["sender_id"] == str(BOT) for row in outgoing)


@pytest.mark.parametrize("reconnect", [False, True], ids=["startup", "reconnect"])
async def test_catchup_merges_three_messages_and_ignores_live_replays(onebot_conversation, reconnect):
    conversation, archive, calls = onebot_conversation
    now = int(time())
    missed = [event(i, f"漏回{i}", time=now - 60 + i) for i in (1, 2, 3)]
    merged = "漏回1\n漏回2\n漏回3"

    async with fake_onebot(conversation, catchup=CatchupSettings(count=8), seen_limit=1) as sockets:
        socket = await sockets.get()
        if reconnect:
            await send_history(socket, await history_request(socket, count=8))
            await socket.close()
            socket = await sockets.get()
        echo = await history_request(socket, count=8)
        await send_history(
            socket, echo, missed[2], None, event({}, "无效消息 ID"),
            event(5, "群聊", message_type="group"), missed[0],
            event(6, "其他号", user_id=999), missed[1], missed[0],
        )
        await expect_reply(socket, merged, 101)
        rows = await wait_for_archived_reply(archive, 101)
        assert [item["message_id"] for item in rows] == ["1", "2", "3", "101"]
        assert [item["text"] for item in rows] == ["漏回1", "漏回2", "漏回3", f"假回复：{merged}"]
        assert [item["ts"] for item in rows[:3]] == [item["time"] for item in missed]
        assert [item["is_self"] for item in rows] == [False, False, False, True]
        assert rows[-1]["sender_id"] == str(BOT)
        assert len(calls) == 1
        assert calls[0][-1] == {"role": "user", "content": merged}
        (user, reply), = archive.recent_turns(conversation.owner_id, 1)
        assert (user.text, reply.text) == (merged, f"假回复：{merged}")

        await post(socket, *missed, event(7, "新的实时消息"))
        await expect_reply(socket, "新的实时消息", 107)
        rows = await wait_for_archived_reply(archive, 107)

    assert [item["message_id"] for item in rows] == ["1", "2", "3", "101", "7", "107"]
    assert len(calls) == 2
    assert calls[-1][-5:-3] == [
        {"role": "user", "content": merged}, {"role": "assistant", "content": f"假回复：{merged}"},
    ]


@pytest.mark.parametrize("excluded", ["self_reply", "nontext_self", "archived", "expired"])
async def test_catchup_skips_ineligible_history(onebot_conversation, excluded):
    conversation, archive, calls = onebot_conversation
    now = int(time())
    old = event(1, "之前发的", time=now - 120)
    entries = [old]
    catchup = CatchupSettings()
    if excluded == "archived":
        archive.append(normalize(old))
    elif excluded == "expired":
        catchup = CatchupSettings(max_age_minutes=1)
    else:
        own = event(2, "手机上回复的", user_id=BOT, time=now - 119, post_type="message_sent")
        if excluded == "nontext_self":
            own["message"] = [{"type": "image", "data": {"file": "fixture.png"}}]
        entries.append(own)
    entries.append(event(4, "应该补回", time=now - 30))

    async with fake_onebot(conversation, catchup=catchup) as sockets:
        socket = await sockets.get()
        await send_history(socket, await history_request(socket), *entries)
        await expect_reply(socket, "应该补回", 104)
        await post(socket, event(3, "新的实时消息"))
        await expect_reply(socket, "新的实时消息", 103)
        rows = await wait_for_archived_reply(archive, 103)

    assert [call[-1]["content"] for call in calls] == ["应该补回", "新的实时消息"]
    expected_ids = ["4", "104", "3", "103"]
    if excluded == "archived":
        expected_ids.insert(0, "1")
    assert [row["message_id"] for row in rows] == expected_ids


async def test_catchup_third_attempt_sends_one_merged_reply(onebot_conversation, monkeypatch, caplog):
    conversation, archive, calls = onebot_conversation
    monkeypatch.setattr(onebot, "HISTORY_RETRY_DELAYS", (0, 0, 0, 0))
    caplog.set_level("INFO", logger=onebot.__name__)
    now = int(time())
    async with fake_onebot(conversation) as sockets:
        socket = await sockets.get()
        echo = await history_request(socket)
        await post(socket, {"retcode": 1404, "data": None, "echo": echo})
        echo = await history_request(socket)
        await post(socket, {"retcode": 0, "data": {"messages": {}}, "echo": echo})
        await send_history(
            socket, await history_request(socket),
            event(2, "漏回2", time=now - 1), event(1, "漏回1", time=now - 2),
        )
        await expect_reply(socket, "漏回1\n漏回2", 101)
        rows = await wait_for_archived_reply(archive, 101)

    assert [row["message_id"] for row in rows] == ["1", "2", "101"]
    assert [call[-1]["content"] for call in calls] == ["漏回1\n漏回2"]
    assert "私聊历史第 1 次拉取失败（ActionError），0 秒后重试" in caplog.messages
    assert "私聊历史第 2 次拉取失败（ActionError），0 秒后重试" in caplog.messages
    assert "私聊历史第 3 次拉取成功" in caplog.messages


async def test_catchup_uses_active_card_reply_cutoff_and_never_replays_other_card(settings, card_document):
    data = settings.data_dir
    init_data_repository(data)
    source = data / "test-card.json"
    Card(card_document).export(source)
    update_card(data, source, "rain")
    update_card(data, source, "mist")
    conversation = load_conversation(settings, fake=True)
    assert switch_card(data, "mist")
    archive = conversation.archive
    now = int(time())
    addressed_to_rain = event(1, "小雨已处理", time=now - 15)
    rain_reply = event(101, "小雨的回复", user_id=BOT, time=now - 5, post_type="message_sent")
    mist_reply = event(102, "小岚的回复", user_id=BOT, time=now - 20, post_type="message_sent")
    for entry, card_id in ((addressed_to_rain, "rain"), (rain_reply, "rain"), (mist_reply, "mist")):
        archive.append(replace(normalize(entry), card_id=card_id))
    async with fake_onebot(conversation) as sockets:
        socket = await sockets.get()
        await send_history(
            socket, await history_request(socket), mist_reply, rain_reply, addressed_to_rain,
            event(2, "小岚已处理", time=now - 25),
            event(3, "需要小岚补回", time=now - 10),
        )
        await expect_reply(socket, "需要小岚补回", 103)
        rows = await wait_for_archived_reply(archive, 103)
    assert [(row["message_id"], row["card_id"]) for row in rows[-2:]] == [("3", "mist"), ("103", "mist")]


async def test_catchup_splits_chat_and_commands_in_order(settings, card_document):
    data = settings.data_dir
    init_data_repository(data)
    source = data / "test-card.json"
    Card(card_document).export(source)
    update_card(data, source, "rain")
    update_card(data, source, "mist")
    conversation = load_conversation(settings, fake=True)
    now = int(time())
    async with fake_onebot(conversation) as sockets:
        socket = await sockets.get()
        await send_history(
            socket, await history_request(socket),
            event(5, "切卡后第二句", time=now - 25),
            event(3, "/切换 mist", time=now - 27),
            event(1, "切卡前第一句", time=now - 29),
            event(2, "切卡前第二句", time=now - 28),
            event(4, "切卡后第一句", time=now - 26),
        )
        await expect_reply(socket, "切卡前第一句\n切卡前第二句", 101)
        command_reply = json.loads(await socket.recv())
        assert command_reply["action"] == "send_private_msg"
        assert command_reply["params"]["message"][0]["data"]["text"] == "已切换到 小雨（mist）。"
        await post(socket, {"retcode": 0, "data": {"message_id": 102}, "echo": command_reply["echo"]})
        await expect_reply(socket, "切卡后第一句\n切卡后第二句", 103)
        rows = await wait_for_archived_reply(conversation.archive, 103)
    assert [(row["message_id"], row["card_id"], row.get("command")) for row in rows] == [
        ("1", "rain", None), ("2", "rain", None), ("101", "rain", None),
        ("3", "rain", "receipt"), ("102", "rain", "receipt"),
        ("4", "mist", None), ("5", "mist", None), ("103", "mist", None),
    ]


async def test_catchup_retries_unprocessed_commands_after_receipt_failure(settings, card_document):
    settings = replace(settings, embedding=replace(settings.embedding, dimensions=2))
    data = settings.data_dir
    init_data_repository(data)
    source = data / "test-card.json"
    Card(card_document).export(source)
    update_card(data, source, "rain")
    store = MemoryStore(data, settings.embedding)
    conversation = load_conversation(settings, fake=True)
    archive = conversation.archive
    now = int(time())
    first = event(1, "/记住 合成甲标签", time=now - 30)
    second = event(2, "/记住 合成乙标签", time=now - 29)
    last = event(3, "/记住 合成丙标签", time=now - 28)
    chats = [event(4, "合成第一句", time=now - 27), event(5, "合成第二句", time=now - 26)]
    async with fake_onebot(conversation, seen_limit=1) as sockets:
        socket = await sockets.get()
        await send_history(socket, await history_request(socket), first, second, last, *chats)
        await expect_reply(socket, "已记住：合成甲标签", 101, receipt=True)
        failed = json.loads(await socket.recv())
        assert failed["params"]["message"][0]["data"]["text"] == "已记住：合成乙标签"
        assert [row["message_id"] for row in archive_rows(archive)] == ["1", "101", "2"]
        await post(socket, {"retcode": 1, "status": "failed", "echo": failed["echo"]})
        await socket.close()

        socket = await sockets.get()
        sent = event(101, "已记住：合成甲标签", user_id=BOT, post_type="message_sent")
        await send_history(socket, await history_request(socket), sent, first, second, last, *chats)
        await expect_reply(socket, "已记住：合成丙标签", 103, receipt=True)
        await expect_reply(socket, "合成第一句\n合成第二句", 104)
        rows = await wait_for_archived_reply(archive, 104)
        await post(socket, last, *chats, event(6, "测试实时消息"))
        await expect_reply(socket, "测试实时消息", 105)
    assert [row["message_id"] for row in rows] == ["1", "101", "2", "3", "103", "4", "5", "104"]
    memories = store.important_memories(now + 60, min_confidence=0, limit=10)
    assert sorted(memory.source_msg_ids for memory in memories) == [("1",), ("2",), ("3",)]


@pytest.mark.parametrize("failure", ["failed", "malformed", "timeout"])
async def test_catchup_failure_keeps_processing_live_events(onebot_conversation, failure, monkeypatch, caplog):
    conversation, archive, calls = onebot_conversation
    monkeypatch.setattr(onebot, "HISTORY_RETRY_DELAYS", (0, 0, 0, 0))
    monkeypatch.setattr(onebot, "HISTORY_ATTEMPT_TIMEOUT_SECONDS", 0.15)
    async with fake_onebot(conversation) as sockets:
        socket = await sockets.get()
        echo = await history_request(socket)
        await post(socket, event(1, "照常回复"))
        await expect_reply(socket, "照常回复", 101)
        for attempt in range(1, 6):
            if failure == "failed":
                await post(socket, {"retcode": 1404, "data": None, "echo": echo})
            if failure == "malformed":
                await post(socket, {"retcode": 0, "data": {"messages": {}}, "echo": echo})
            if attempt < 5:
                echo = await history_request(socket)
        error = "TimeoutError" if failure == "timeout" else "ActionError"
        while f"私聊历史第 5 次拉取失败（{error}），放弃补回" not in caplog.messages:
            await asyncio.sleep(0.01)
        await post(socket, event(2, "放弃后照常回复"))
        await expect_reply(socket, "放弃后照常回复", 102)
        await wait_for_archived_reply(archive, 102)

    assert [call[-1]["content"] for call in calls] == ["照常回复", "放弃后照常回复"]
    assert sum("次拉取失败" in message for message in caplog.messages) == 5


async def test_catchup_skips_live_messages_handled_during_retry(onebot_conversation, monkeypatch):
    conversation, _, calls = onebot_conversation
    conversation.archive = None
    monkeypatch.setattr(onebot, "HISTORY_RETRY_DELAYS", (0, 0, 0, 0))
    now = int(time())
    live = event(3, "实时消息", time=now)
    newer_live = event(4, "另一条实时消息", time=now)
    async with fake_onebot(conversation, seen_limit=1) as sockets:
        socket = await sockets.get()
        echo = await history_request(socket)
        await post(socket, {"retcode": 1404, "data": None, "echo": echo})
        echo = await history_request(socket)
        await post(socket, live, newer_live)
        await expect_reply(socket, "实时消息", 103)
        await expect_reply(socket, "另一条实时消息", 104)

        await send_history(
            socket, echo, live, newer_live,
            event(103, "假回复：实时消息", user_id=BOT, time=now, post_type="message_sent"),
            event(1, "漏回1", time=now - 2), event(2, "漏回2", time=now - 1),
        )
        await expect_reply(socket, "漏回1\n漏回2", 101)
        await post(socket, live, newer_live, event(5, "补回后的实时消息"))
        await expect_reply(socket, "补回后的实时消息", 105)

    assert [call[-1]["content"] for call in calls] == [
        "实时消息", "另一条实时消息", "漏回1\n漏回2", "补回后的实时消息",
    ]


@pytest.mark.parametrize("disconnect_at", ["backoff", "in_flight"])
async def test_catchup_stops_retrying_on_disconnect(onebot_conversation, disconnect_at, monkeypatch, caplog):
    conversation, archive, calls = onebot_conversation
    delay = 30 if disconnect_at == "backoff" else 0
    monkeypatch.setattr(onebot, "HISTORY_RETRY_DELAYS", (delay, 0, 0, 0))
    first_failure = f"私聊历史第 1 次拉取失败（ActionError），{delay} 秒后重试"
    async with fake_onebot(conversation) as sockets:
        socket = await sockets.get()
        echo = await history_request(socket)
        await post(socket, {"retcode": 1404, "data": None, "echo": echo})
        if disconnect_at == "backoff":
            while first_failure not in caplog.messages:
                await asyncio.sleep(0.01)
        else:
            await history_request(socket)
        await socket.close()

        reconnected = await sockets.get()
        await send_history(reconnected, await history_request(reconnected))
        await post(reconnected, event(1, "重连后照常回复"))
        await expect_reply(reconnected, "重连后照常回复", 101)
        await wait_for_archived_reply(archive, 101)

    assert [call[-1]["content"] for call in calls] == ["重连后照常回复"]
    assert [message for message in caplog.messages if "失败" in message] == [first_failure]


async def test_catchup_can_be_disabled(settings, onebot_conversation):
    config = settings.data_dir / "config.yaml"
    config.write_text(config.read_text().replace("enabled: true", "enabled: false"))
    conversation, archive, _ = onebot_conversation
    async with fake_onebot(conversation, catchup=load_settings(settings.data_dir).catchup) as sockets:
        socket = await sockets.get()
        await post(socket, event(1, "实时消息"))
        await expect_reply(socket, "实时消息", 101)
        await wait_for_archived_reply(archive, 101)


def test_catchup_defaults_for_existing_config(settings):
    config = settings.data_dir / "config.yaml"
    config.write_text(config.read_text().replace("catchup:\n  enabled: true\n  count: 20\n  max_age_minutes: 720\n\n", ""))
    assert load_settings(settings.data_dir).catchup == CatchupSettings(enabled=True, count=20, max_age_minutes=720)


async def test_recent_message_ids_evict_in_fifo_order(settings, card_document):
    config = settings.data_dir / "config.yaml"
    config.write_text(config.read_text().replace("seen_limit: 10000", "seen_limit: 2"))
    settings = load_settings(settings.data_dir)
    replies = []

    async def deliver(text):
        replies.append(text)
        return str(len(replies))

    conversation = Conversation(settings, PromptBuilder(Card(card_document), "小舟"), FakeLLM(), archive=None)
    adapter = OneBot(settings.onebot_url, conversation, seen_limit=settings.seen_limit)
    incoming = asyncio.Queue()
    for message_id, text in [
        ("1", "第一条"), ("2", "第二条"), ("1", "第一条重复"),
        ("3", "第三条"), ("2", "第二条重复"), ("1", "第一条已淘汰"),
    ]:
        message = replace(local_message(settings.owner_id, text, "qq"), message_id=message_id)
        incoming.put_nowait(partial(adapter._respond, [message], str(BOT), deliver))
    task = asyncio.create_task(adapter._reply(incoming))
    await asyncio.sleep(0)
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task

    assert replies == ["假回复：第一条", "假回复：第二条", "假回复：第三条", "假回复：第一条已淘汰"]
    assert list(adapter.seen) == ["3", "1"]


def test_seen_limit_defaults_for_existing_config(settings):
    config = settings.data_dir / "config.yaml"
    config.write_text(config.read_text().replace("  seen_limit: 10000\n", ""))
    assert load_settings(settings.data_dir).seen_limit == 10_000


async def test_status_poll_alerts_once_until_qq_recovers(onebot_conversation, running_alerts):
    conversation, _, _ = onebot_conversation
    async with running_alerts(status_poll_minutes=0.0005) as (alerts, messages):
        async with fake_onebot(conversation, catchup=CatchupSettings(enabled=False), alerts=alerts) as sockets:
            socket = await sockets.get()
            for _ in range(3):
                await send_status(socket, await status_request(socket), False)
            subject, body = await messages.get()
            assert subject.endswith("QQ 离线")
            assert "重新扫码" in body
            await send_status(socket, await status_request(socket), True)
            subject, body = await messages.get()
            assert subject.endswith("QQ 离线已恢复")
            assert "持续时长：" in body
            await send_status(socket, await status_request(socket), True)
            await status_request(socket)
            assert messages.empty()
    records = [json.loads(line) for line in alerts.path.read_text().splitlines()]
    assert [(item["event"], item["status"]) for item in records] == [
        ("qq_offline", "alert"), ("qq_offline", "recovery"),
    ]
    assert records[1]["duration_seconds"] > 0


async def test_bot_offline_notice_alerts_without_using_notice_text(onebot_conversation, running_alerts):
    conversation, _, calls = onebot_conversation
    async with running_alerts(status_poll_minutes=0.0005) as (alerts, messages):
        async with fake_onebot(conversation, catchup=CatchupSettings(enabled=False), alerts=alerts) as sockets:
            socket = await sockets.get()
            first = await status_request(socket)
            await post(socket, {"post_type": "notice", "notice_type": "bot_offline", "message": "fixture-private"})
            await send_status(socket, first, True)
            subject, body = await messages.get()
            assert subject.endswith("QQ 离线")
            assert "fixture-private" not in body
            next_poll = await status_request(socket)
            assert messages.empty()
            await send_status(socket, next_poll, True)
            subject, _ = await messages.get()
            assert subject.endswith("已恢复")
    assert not calls
    assert "fixture-private" not in alerts.path.read_text()


async def test_websocket_outage_alerts_and_recovers_on_reconnect(onebot_conversation, running_alerts):
    conversation, _, _ = onebot_conversation
    first_status = asyncio.Event()

    async def server(socket):
        await send_status(socket, await status_request(socket), True)
        first_status.set()
        await socket.wait_closed()

    async with running_alerts(websocket_down_minutes=0.002) as (alerts, messages):
        worker = None
        try:
            async with serve(server, "127.0.0.1", 0) as fake:
                port = fake.sockets[0].getsockname()[1]
                adapter = OneBot(
                    f"ws://127.0.0.1:{port}", conversation, reconnect_seconds=0.02,
                    catchup=CatchupSettings(enabled=False), alerts=alerts,
                )
                worker = asyncio.create_task(adapter.run())
                await first_status.wait()
                assert messages.empty()
            subject, _ = await messages.get()
            assert subject.endswith("OneBot WebSocket 断开")
            assert messages.empty()
            async with serve(server, "127.0.0.1", port):
                subject, _ = await messages.get()
                assert subject.endswith("OneBot WebSocket 断开已恢复")
        finally:
            if worker is not None:
                worker.cancel()
                with suppress(asyncio.CancelledError):
                    await worker


@pytest.mark.parametrize("failure", [
    {"retcode": 1006514}, {"retcode": "1006514"},
    {"retcode": 1200, "message": "sendMsg failed: result=1006514 fixture-private"},
    {"retcode": 1200, "wording": "sendMsg failed: result=1006514 fixture-private"},
])
async def test_private_send_failure_alert_and_recovery(onebot_conversation, running_alerts, failure):
    conversation, archive, _ = onebot_conversation
    async with running_alerts() as (alerts, messages):
        async with fake_onebot(conversation, catchup=CatchupSettings(enabled=False), alerts=alerts) as sockets:
            socket = await sockets.get()
            await send_status(socket, await status_request(socket), True)
            for message_id, response in enumerate(({"retcode": 1200, "message": "result=10065141"}, failure, failure), 1):
                await post(socket, event(message_id, "fixture-private"))
                request = json.loads(await socket.recv())
                assert request["action"] == "send_private_msg"
                await post(socket, {**response, "echo": request["echo"]})
            subject, body = await messages.get()
            assert subject.endswith("QQ 私聊发送失败（疑似假在线）")
            assert "fixture-private" not in body
            await post(socket, event(4, "恢复"))
            await expect_reply(socket, "恢复", 104)
            await wait_for_archived_reply(archive, 104)
            assert (await messages.get())[0].endswith("已恢复")
            assert messages.empty()
    assert "fixture-private" not in alerts.path.read_text()


async def test_smtp_failure_is_logged_without_blocking_chat(onebot_conversation, running_alerts, caplog):
    conversation, archive, _ = onebot_conversation
    release = Event()

    def fail():
        release.wait(5)
        raise smtplib.SMTPAuthenticationError(535, b"fixture-private-error")

    async with running_alerts(status_poll_minutes=0.0005, send=fail) as (alerts, messages):
        async with fake_onebot(conversation, catchup=CatchupSettings(enabled=False), alerts=alerts) as sockets:
            socket = await sockets.get()
            await send_status(socket, await status_request(socket), False)
            await messages.get()
            try:
                echo = await status_request(socket)
                await post(socket, event(1, "SMTP 正在等待"))
                await expect_reply(socket, "SMTP 正在等待", 101)
                await wait_for_archived_reply(archive, 101)
            finally:
                release.set()
            await send_status(socket, echo, True)
            assert (await messages.get())[0].endswith("已恢复")
    assert "SMTPAuthenticationError" in caplog.text
    assert "fixture-private-error" not in caplog.text
    records = [json.loads(line) for line in alerts.path.read_text().splitlines()]
    assert [item["status"] for item in records[:3]] == ["alert", "smtp_failed", "recovery"]


async def test_system_private_text_skips_live_and_catchup(settings, onebot_conversation):
    conversation, archive, calls = onebot_conversation
    path = settings.data_dir / "config.yaml"
    text = "新增自定义系统提示"
    config = path.read_text().replace('    - "我们已成功添加为好友，现在可以开始聊天啦~"', f'    - "{text}"')
    path.write_text(config)
    system_texts = load_settings(settings.data_dir).qq_system_texts
    assert system_texts == (DEFAULT_QQ_SYSTEM_TEXTS[0], text)
    now = int(time())
    async with fake_onebot(conversation, system_private_texts=system_texts) as sockets:
        socket = await sockets.get()
        await send_history(
            socket, await history_request(socket),
            event(1, "真正漏回", time=now - 5),
            event(2, text, time=now - 4),
            event(3, system_texts[0], user_id=BOT, post_type="message_sent", time=now - 3),
        )
        await expect_reply(socket, "真正漏回", 101)
        await post(socket, event(4, system_texts[0]), event(5, text, post_type="notice", notice_type="friend_add"),
                   event(6, text + "，这是我的消息"))
        await expect_reply(socket, text + "，这是我的消息", 106)
        rows = await wait_for_archived_reply(archive, 106)
    assert [call[-1]["content"] for call in calls] == ["真正漏回", text + "，这是我的消息"]
    assert [row["message_id"] for row in rows] == ["1", "101", "6", "106"]


async def test_catchup_commands_and_bare_answers_do_not_confirm_qq_requests(settings, onebot_conversation):
    original, archive, calls = onebot_conversation
    settings = replace(settings, embedding=replace(settings.embedding, dimensions=2))
    store = MemoryStore(settings.data_dir, settings.embedding)
    conversation = Conversation(
        settings, original.prompt, original.llm, archive=archive, retriever=MemoryRetriever(settings, store, None),
    )
    now = int(time())
    fresh = store.insert(Memory("合成蓝色标签", "fact", now), (1, 0))
    missed = store.insert(Memory("合成橙色书签", "fact", now), (0, 1))
    offer = "请选择要删除的记忆。回复编号，或回复「确认」选择第 1 条。"
    async with fake_onebot(conversation) as sockets:
        socket = await sockets.get()
        echo = await history_request(socket)
        await post(socket, event(1, "/删除 蓝色标签"))
        await expect_reply(socket, f"{offer}\n1. 合成蓝色标签", 101, receipt=True)
        await wait_for_archived_reply(archive, 101)
        await send_history(
            socket, echo,
            event(2, "确认", time=now - 5),
            event(3, "/删除 橙色书签", time=now - 4),
            event(4, "好", time=now - 3),
            event(5, "补回的普通消息", time=now - 2),
        )
        await expect_reply(socket, "确认", 102)
        await expect_reply(socket, f"{offer}\n1. 合成橙色书签", 103, receipt=True)
        await expect_reply(socket, "好\n补回的普通消息", 104)
        assert store.get(fresh).state == store.get(missed).state == "active"
        await post(socket, event(6, "确认"))
        await expect_reply(socket, "已移入回收站。相关文件将在夜间重试清理。", 106, receipt=True)
        rows = await wait_for_archived_reply(archive, 106)
    assert store.get(fresh).state == "active" and store.get(missed).state == "trash"
    assert [call[-1]["content"] for call in calls] == ["确认", "好\n补回的普通消息"]
    assert [row.get("command") for row in rows] == [
        "receipt", "receipt", None, None, "receipt", "receipt", None, None, None, "receipt", "receipt",
    ]


async def test_catchup_scans_only_the_configured_archive_days(onebot_conversation, monkeypatch):
    conversation, archive, _ = onebot_conversation
    now = int(datetime(2026, 12, 1, 0, 10, tzinfo=archive.timezone).timestamp())
    monkeypatch.setattr(onebot, "time", lambda: now)
    for message_id, timestamp in ((1, now - 1200), (2, now - 86400 * 3), (3, now - 1201)):
        archive.append(Message("inner", "qq", "private", str(OWNER), str(message_id), "历史", timestamp, False))
    paths = []
    original = core_archive._reverse_lines

    def record_path(path):
        paths.append(path.name)
        return original(path)

    monkeypatch.setattr(core_archive, "_reverse_lines", record_path)
    async with fake_onebot(conversation, catchup=CatchupSettings(max_age_minutes=20)) as sockets:
        socket = await sockets.get()
        await send_history(
            socket, await history_request(socket), event(1, "已经归档", time=now - 1200),
            event(2, "只在更老的文件同号", time=now - 850), event(3, "同日但早于时限", time=now - 10),
        )
        await expect_reply(socket, "只在更老的文件同号\n同日但早于时限", 102)
    assert paths == ["2026-12-01.jsonl", "2026-11-30.jsonl"]


@pytest.mark.parametrize("value, expected", [
    ([{"type": "image", "data": {}}, {"type": "text", "data": {"text": "中文"}}], "中文"),
    ("说&#91;你好&#93;&amp;[CQ:image,file=test]", "说[你好]&"),
])
def test_normalize_onebot_segments_and_cq_text(value, expected):
    message = normalize(event(5, "", message=value))
    assert message is not None
    assert (message.text, message.sender_id, message.message_id, message.platform) == (
        expected, str(OWNER), "5", "qq",
    )
