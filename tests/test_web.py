import asyncio
import json
import logging
import socket
import sys
from contextlib import aclosing, asynccontextmanager
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from secrets import token_urlsafe
from time import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
import yaml
from aiohttp import ClientSession, CookieJar, FormData, WSServerHandshakeError, WSMsgType
from aiohttp.test_utils import TestClient, TestServer

from app.config import EmbeddingSettings, ExtractionSettings, load_settings
from app.core.archive import DailyArchive
from app.core.messages import Message
from app.inner import commands as inner_commands, conversation as inner_conversation
from app.inner.commands import ChatCommands, PendingConfirmation
from app.inner.conversation import Conversation, load_conversation
from app.inner.prompt import PromptBuilder
from app.memory.data_repository import init_data_repository, list_cards, update_card
from app.memory.extract import Extractor
from app.memory.retrieve import MemoryRetriever
from app.memory.store import Memory, MemoryStore
from app.persona.card import Card
from app.web import auth, chat as web_chat
from app.web.config import MergeWindowSettings
from app.web.server import STATIC_FILES, create_app

ROOT = Path(__file__).resolve().parents[1]
SHORT_MERGE_WINDOW = MergeWindowSettings(
    quiet_wait_seconds=2, active_wait_seconds=4, continue_wait_seconds=2, max_wait_seconds=8,
)


def write_credentials(settings):
    password = token_urlsafe(24)
    (settings.data_dir / ".env").write_text(
        f"WEB_PASSWORD_HASH={auth.hash_password(password)}\nWEB_SESSION_SECRET={token_urlsafe(32)}\n",
        encoding="utf-8",
    )
    return password


def web_conversation(settings, card_document):
    settings = replace(settings, onebot_enabled=False, web=replace(
        settings.web, enabled=True, merge_window=MergeWindowSettings(enabled=False),
    ))
    archive = DailyArchive(settings.data_dir, settings.archive_timezone)
    prompts = []

    class FakeLLM:
        async def complete(self, messages):
            prompts.append(messages)
            return "合成回复"

    conversation = Conversation(settings, PromptBuilder(Card(card_document), settings.user_name), FakeLLM(), archive=archive)
    return settings, conversation, prompts


@pytest.fixture
def setup_web(settings, card_document):
    settings, conversation, prompts = web_conversation(settings, card_document)
    return settings, write_credentials(settings), conversation, prompts


@pytest.fixture
def passwordless_web(settings, card_document, monkeypatch):
    settings, conversation, _ = web_conversation(settings, card_document)
    settings = replace(settings, web=replace(settings.web, secure_cookie=False))
    monkeypatch.setattr("app.web.server.load_file_environment", lambda *_: {"WEB_SESSION_SECRET": token_urlsafe(32)})
    return settings, conversation


@asynccontextmanager
async def web_client(settings, conversation):
    async with TestClient(
        TestServer(create_app(settings, conversation)), cookie_jar=CookieJar(unsafe=True),
    ) as client:
        yield client


async def login(client, password):
    response = await client.post("/api/login", json={"password": password})
    assert response.status == 200
    assert await response.json() == {"user": {"name": "小舟"}, "password": True}
    return response.cookies[auth.COOKIE_NAME]


async def frame(ws, kind):
    received = await ws.receive_json(timeout=3)
    assert received["type"] == kind
    return received


async def send(ws, text, client_id=None):
    client_id = client_id or str(uuid4())
    await ws.send_json({"type": "send", "text": text, "client_id": client_id})
    return client_id


@pytest.fixture
def merge_web(settings, card_document, monkeypatch):
    @asynccontextmanager
    async def start(*, window=SHORT_MERGE_WINDOW, seen_limit=None, clock_origin=None):
        config = replace(
            settings, web=replace(settings.web, merge_window=window), seen_limit=seen_limit or settings.seen_limit,
        )
        loop = asyncio.get_running_loop()
        now = loop.time() if clock_origin is None else clock_origin
        origin = now
        prompts, batches = [], []
        sessions = {"first", "second"}

        class FakeLLM:
            async def complete(self, messages):
                prompts.append(messages[-1]["content"])
                return "合成回复"

        archive = DailyArchive(config.data_dir, config.archive_timezone)
        conversation = Conversation(
            config, PromptBuilder(Card(card_document), config.user_name), FakeLLM(),
            archive=archive,
        )
        respond_batch = conversation.respond_batch

        async def record_batch(messages, *, expected_card_id, collect_followups=None):
            batches.append((expected_card_id, [message.message_id for message in messages]))
            return await respond_batch(
                messages, expected_card_id=expected_card_id, collect_followups=collect_followups,
            )

        peer = web_chat.Peer(SimpleNamespace(closed=False), "first")
        other = web_chat.Peer(SimpleNamespace(closed=False), "second")
        chat = web_chat.WebChat(config, conversation, SimpleNamespace(active=sessions.__contains__))
        chat.peers = {peer}

        def queue(client_id, text="合成消息", sender=peer):
            chat._queue_message(sender, {"client_id": client_id, "text": text})

        async def advance(seconds):
            nonlocal now
            now = origin + seconds
            for _ in range(5):
                await asyncio.sleep(0)

        def frames(sender=peer):
            return [sender.outbox.get_nowait() for _ in range(sender.outbox.qsize())]

        def rows():
            return [row for _, _, row in archive.pending_records({})]

        with monkeypatch.context() as patch:
            patch.setattr(loop, "time", lambda: now)
            patch.setattr(conversation, "respond_batch", record_batch)
            async with aclosing(chat.run(None)) as runner:
                await anext(runner)
                yield SimpleNamespace(
                    chat=chat, conversation=conversation, batches=batches, prompts=prompts,
                    queue=queue, advance=advance, frames=frames, rows=rows, other=other, sessions=sessions,
                    runner=runner, peer=peer,
                )

    return start


@pytest.mark.parametrize("origin", [0.0, 2.2])  # 32.2 - 2.2 rounds slightly above 30.
async def test_merge_window_quiet_and_active_waits(merge_web, origin):
    async with merge_web(clock_origin=origin) as web:
        web.queue("quiet")
        await web.advance(1.99)
        assert web.batches == web.frames() == []
        await web.advance(2)
        assert web.batches == [(None, ["send-quiet"])]

        await web.advance(30)
        web.queue("active")
        await web.advance(33.99)
        assert web.batches == [(None, ["send-quiet"])]
        await web.advance(34)
        assert web.batches[-1] == (None, ["send-active"])

        await web.advance(61)
        web.queue("quiet-again")
        await web.advance(63)
        assert web.batches[-1] == (None, ["send-quiet-again"])


async def test_merge_window_continuations_reach_the_original_cap(merge_web, caplog):
    caplog.set_level(logging.INFO, logger=web_chat.__name__)
    async with merge_web() as web:
        for index in range(6):
            await web.advance(index * 1.5)
            web.queue(str(index))
        await web.advance(7.99)
        assert web.batches == []
        await web.advance(8)
        assert web.batches == [(None, [f"send-{index}" for index in range(6)])]
        assert "条数=6 等待=8.000秒 原因=达到上限" in caplog.text

        await web.advance(9)
        web.queue("active")
        await web.advance(9.5)
        web.queue("shortens")
        await web.advance(11.49)
        assert len(web.batches) == 1
        await web.advance(11.5)
        assert web.batches[-1] == (None, ["send-active", "send-shortens"])


@pytest.mark.parametrize("gap", [7, 11])
async def test_default_merge_window_combines_messages_without_typing_events(merge_web, gap):
    async with merge_web(window=MergeWindowSettings()) as web:
        web.queue("first", "现在几点了")
        await web.advance(gap)
        assert web.batches == []
        web.queue("second", "你清楚吗")
        await web.advance(gap + 11.99)
        assert web.batches == []
        await web.advance(gap + 12)
        assert web.batches == [(None, ["send-first", "send-second"])]
        assert web.prompts == ["现在几点了\n你清楚吗"]
        assert [item["text"] for item in web.frames() if item.get("role") == "bot"] == ["合成回复"]


async def test_default_merge_window_caps_continuous_messages_at_thirty_seconds(merge_web):
    async with merge_web(window=MergeWindowSettings()) as web:
        for index, at in enumerate((0, 11, 22)):
            await web.advance(at)
            web.queue(str(index))
        await web.advance(29.99)
        assert web.batches == []
        await web.advance(30)
        assert web.batches == [(None, ["send-0", "send-1", "send-2"])]


async def test_old_composing_frames_have_no_effect_on_message_timing(merge_web):
    async with merge_web(window=MergeWindowSettings()) as web:
        web.queue("first")
        await web.advance(1)
        await web.chat._handle(web.peer, '{"type":"composing","card_id":"inner","active":false}')
        assert web.batches == web.frames() == []
        await web.advance(11)
        await web.chat._handle(web.peer, '{"type":"composing","card_id":"inner","active":true}')
        await web.advance(12)
        assert web.batches == [(None, ["send-first"])]
        assert all(item["type"] != "error" for item in web.frames())


async def test_merge_window_archives_and_acknowledges_three_messages_once(merge_web, caplog):
    caplog.set_level(logging.INFO, logger=web_chat.__name__)
    async with merge_web() as web:
        texts = ["合成紫藤", "合成风铃", "合成陶罐"]
        for index, arrived in enumerate((0, 0.5, 1.5)):
            await web.advance(arrived)
            web.queue(str(index), texts[index])
        await web.advance(3)
        web.queue("1", "同一 ID 不覆盖原文")
        web.queue("1", "换一个连接重发", web.other)
        await web.advance(3.49)
        assert web.rows() == web.frames() == []
        await web.advance(3.5)
        ids = ["send-0", "send-1", "send-2"]
        assert web.batches == [(None, ids)]
        assert web.prompts == ["\n".join(texts)]
        assert len(web.rows()) == 4
        assert [(row.message_id, row.text) for row in web.rows()[:3]] == list(zip(ids, texts))
        assert web.rows()[-1].is_self and web.rows()[-1].reply_to == ids
        frames = web.frames()
        assert [item["type"] for item in frames] == [
            "ack", "message", "ack", "message", "ack", "message", "typing", "message", "typing",
        ]
        acks = [item for item in frames if item["type"] == "ack"]
        assert [item["client_id"] for item in acks] == ["0", "1", "2"]
        assert web.frames(web.other) == [acks[1]]
        assert list(web.chat.receipts.items()) == list(zip(ids, (item["ts"] for item in acks)))
        assert [item["on"] for item in frames if item["type"] == "typing"] == [True, False]
        assert [item["text"] for item in frames if item.get("role") == "bot"] == ["合成回复"]

        web.queue("1", texts[1])
        await web.advance(3.5)
        assert web.frames() == [acks[1]]
        assert len(web.rows()) == 4 and len(web.batches) == len(web.prompts) == 1
        assert all(text not in caplog.text for text in texts)


async def test_merge_window_flushes_before_a_command_and_confirmation_is_immediate(merge_web, monkeypatch):
    async with merge_web() as web:
        web.queue("ordinary")
        await web.advance(0.5)
        assert web.batches == []
        web.queue("command", "／帮助")
        await web.advance(0.5)
        assert web.batches == [(None, ["send-ordinary"]), (None, ["send-command"])]
        assert [row.command for row in web.rows()] == [None, None, "receipt", "receipt"]

        commands = web.conversation._commands
        source = replace(web.rows()[2], text="/删除 合成松针标签")
        commands.open_confirmation(PendingConfirmation(
            "删除", "合成松针标签", source, [Memory("合成松针标签", "fact", source.ts)], 0, 0,
        ), source.ts)

        async def confirm(command, card):
            assert command.choice == 1
            return "合成确认回执"

        monkeypatch.setattr(commands, "_confirm", confirm)
        web.queue("answer", "１")
        await web.advance(0.5)
        assert web.batches[-1] == (None, ["send-answer"])
        assert web.rows()[-1].text == "合成确认回执"
        assert not commands.pending
        assert len(web.prompts) == 1


@pytest.mark.parametrize(("text", "platform", "card", "ts", "expires", "immediate", "cleared"), [
    ("/帮助", "web", "alpha", 12, 50, True, True),
    ("／帮助", "qq", "alpha", 12, 50, True, False),
    ("/未知", "web", "alpha", 12, 50, False, True),
    ("确认", "web", "alpha", 12, 50, True, True),
    ("取消", "web", "alpha", 12, 50, True, True),
    ("１", "web", "alpha", 12, 50, True, True),
    ("99", "web", "alpha", 12, 50, True, True),
    ("随便聊聊", "web", "alpha", 12, 50, False, True),
    ("确认", "qq", "alpha", 12, 50, False, False),
    ("确认", "web", "beta", 12, 50, False, True),
    ("确认", "web", "alpha", 11, 50, False, False),
    ("确认", "web", "alpha", 12, 49, False, True),
])
def test_immediate_classification_matches_take_without_consuming_confirmation(
    settings, monkeypatch, text, platform, card, ts, expires, immediate, cleared,
):
    monkeypatch.setattr(inner_commands, "monotonic", lambda: 49)
    commands = ChatCommands(settings, None, None)
    source = Message("inner", "web", "private", settings.owner_id, "0", "/删除 合成记忆", 10, False, card_id="alpha")
    pending = PendingConfirmation("删除", "合成记忆", source, [Memory("合成记忆", "fact", 10)], expires, 12)
    commands.pending["web"] = pending
    message = replace(source, platform=platform, text=text, ts=ts)
    assert commands.is_immediate(message, card_id=card) is immediate
    assert commands.pending == {"web": pending}
    assert (commands.take(message, recovered=False, card_id=card) is not None) is immediate
    assert ("web" not in commands.pending) is cleared


async def test_merge_window_splits_cards_and_reports_card_change_for_each_message(merge_web):
    async with merge_web() as web:
        web.conversation.card_id = "alpha"
        web.queue("alpha-one")
        await web.advance(0.5)
        web.queue("alpha-two")
        await web.advance(1)
        web.conversation.card_id = "beta"
        web.queue("beta")
        await web.advance(1)
        assert web.batches == [("alpha", ["send-alpha-one", "send-alpha-two"])]
        assert [(item["code"], item["client_id"]) for item in web.frames()] == [
            ("card_changed", "alpha-one"), ("card_changed", "alpha-two"),
        ]
        await web.advance(5)
        assert web.batches[-1] == ("beta", ["send-beta"])
        assert [(row.message_id, row.card_id) for row in web.rows() if not row.is_self] == [("send-beta", "beta")]


@pytest.mark.parametrize("failure", ["model", "archive"])
async def test_merge_window_reports_failure_per_message(merge_web, monkeypatch, failure):
    async with merge_web(seen_limit=1) as web:
        if failure == "model":
            async def fail_model(messages):
                raise RuntimeError("合成异常")

            monkeypatch.setattr(web.conversation.llm, "complete", fail_model)
        else:
            append = web.conversation.archive.append

            def fail_archive(message):
                if message.message_id == "send-b":
                    raise OSError("合成异常")
                append(message)

            monkeypatch.setattr(web.conversation.archive, "append", fail_archive)
        web.queue("a")
        web.queue("b")
        web.queue("c")
        await web.advance(0)
        await web.advance(2)
        errors = [(item["code"], item.get("client_id")) for item in web.frames() if item["type"] == "error"]
        if failure == "model":
            assert errors == [("reply_failed", None)] * 3
            assert [row.message_id for row in web.rows()] == ["send-a", "send-b", "send-c"]
        else:
            assert errors == [("reply_failed", None), ("send_failed", "b"), ("send_failed", "c")]
            assert [row.message_id for row in web.rows()] == ["send-a"]


async def test_merge_window_revises_an_unsent_reply(merge_web, monkeypatch):
    async with merge_web() as web:
        finish = asyncio.Event()
        complete = web.conversation.llm.complete

        async def slow_first(messages):
            reply = await complete(messages)
            if len(web.prompts) == 1:
                await finish.wait()
                return "不应送达的合成初稿"
            return reply

        monkeypatch.setattr(web.conversation.llm, "complete", slow_first)
        web.queue("first", "现在几点了")
        await web.advance(0)
        await web.advance(2)
        assert web.prompts == ["现在几点了"]
        await web.advance(3)
        web.queue("second", "你清楚吗")
        finish.set()
        await web.advance(4)

        assert web.prompts == ["现在几点了", "现在几点了\n你清楚吗"]
        rows = web.rows()
        assert [row.message_id for row in rows[:-1]] == ["send-first", "send-second"]
        assert rows[-1].is_self and rows[-1].reply_to == ["send-first", "send-second"]
        frames = web.frames()
        assert [item["client_id"] for item in frames if item["type"] == "ack"] == ["first", "second"]
        assert [item["text"] for item in frames if item["type"] == "message" and item["role"] == "bot"] == ["合成回复"]


async def test_merge_window_uses_arrival_times_for_messages_queued_after_the_cap(merge_web, monkeypatch):
    async with merge_web() as web:
        finish = asyncio.Event()
        complete = web.conversation.llm.complete

        async def slow_first(messages):
            if len(web.batches) == 1:
                await finish.wait()
            return await complete(messages)

        monkeypatch.setattr(web.conversation.llm, "complete", slow_first)
        web.queue("first", "合成第一批")
        await web.advance(0)
        await web.advance(2)
        await web.advance(8)
        web.queue("second", "合成第二批")
        await web.advance(9)
        web.queue("third", "合成补充")
        await web.advance(12)
        web.queue("fourth", "合成第三批")
        await web.advance(17)
        assert web.batches == [(None, ["send-first"])]
        finish.set()
        await web.advance(17)
        assert web.batches == [
            (None, ["send-first"]), (None, ["send-second", "send-third"]), (None, ["send-fourth"]),
        ]
        assert web.prompts == ["合成第一批", "合成第二批\n合成补充", "合成第三批"]
        assert [row.message_id for row in web.rows() if not row.is_self] == [
            "send-first", "send-second", "send-third", "send-fourth",
        ]


async def test_merge_window_disabled_processes_each_message_immediately(merge_web):
    async with merge_web(window=MergeWindowSettings(enabled=False)) as web:
        web.queue("one")
        web.queue("two")
        await web.advance(0)
        assert web.batches == [(None, ["send-one"]), (None, ["send-two"])]
        assert len(web.prompts) == 2


async def test_merge_window_drops_a_session_revoked_while_waiting(merge_web):
    async with merge_web() as web:
        web.queue("revoked")
        await web.advance(0)
        web.sessions.remove("first")
        web.queue("valid", sender=web.other)
        await web.advance(1)
        await web.advance(3)
        assert web.batches == [(None, ["send-valid"])]
        assert web.frames() == []
        assert [item["client_id"] for item in web.frames(web.other) if item["type"] == "ack"] == ["valid"]


@pytest.mark.parametrize("via_shutdown", [False, True])
async def test_merge_window_shutdown_submits_waiting_batch_and_replay_only_acks(
    merge_web, caplog, monkeypatch, via_shutdown,
):
    caplog.set_level(logging.INFO, logger=web_chat.__name__)
    async with merge_web() as web:
        web.queue("replay")
        web.queue("second")
        await web.advance(1)
        if via_shutdown:
            async def close_peers(*, code):
                assert code == 1001

            monkeypatch.setattr(web.chat, "close_peers", close_peers)
            await web.chat.shutdown(None)
        else:
            await web.runner.aclose()
        assert web.batches == [(None, ["send-replay", "send-second"])]
        assert len(web.rows()) == 3 and web.rows()[-1].reply_to == ["send-replay", "send-second"]
        assert [item["client_id"] for item in web.frames() if item["type"] == "ack"] == ["replay", "second"]
        assert "条数=2 等待=1.000秒 原因=关闭" in caplog.text
        await web.runner.aclose()

        async with aclosing(web.chat.run(None)) as restart:
            await anext(restart)
            web.queue("replay")
            await web.advance(1)
            assert [item["client_id"] for item in web.frames() if item["type"] == "ack"] == ["replay"]
            assert len(web.batches) == 1 and len(web.rows()) == 3


def test_merge_window_config_defaults_and_partial_override(settings):
    path = settings.data_dir / "config.yaml"
    document = yaml.safe_load(path.read_text())
    assert settings.web.merge_window == MergeWindowSettings()
    del document["web"]["merge_window"]
    path.write_text(yaml.safe_dump(document))
    assert load_settings(settings.data_dir).web.merge_window == MergeWindowSettings()
    document["web"]["merge_window"] = {"enabled": False, "continue_wait_seconds": 3.5}
    path.write_text(yaml.safe_dump(document))
    assert load_settings(settings.data_dir).web.merge_window == MergeWindowSettings(False, continue_wait_seconds=3.5)
    document["web"]["merge_window"].update(composing_grace_seconds=3, composing_max_wait_seconds=30)
    path.write_text(yaml.safe_dump(document))
    assert load_settings(settings.data_dir).web.merge_window == MergeWindowSettings(False, continue_wait_seconds=3.5)


@pytest.mark.parametrize(("window", "field"), [
    (None, ""), ([], ""), ({"enabled": "true"}, ".enabled"),
    ({"quiet_gap_seconds": 0}, ".quiet_gap_seconds"),
    ({"quiet_wait_seconds": float("inf")}, ".quiet_wait_seconds"),
    ({"active_wait_seconds": float("nan")}, ".active_wait_seconds"),
    ({"continue_wait_seconds": True}, ".continue_wait_seconds"),
    ({"max_wait_seconds": 3}, ".max_wait_seconds"), ({"unknown": 1}, ""),
])
def test_merge_window_config_rejects_invalid_values(settings, window, field):
    path = settings.data_dir / "config.yaml"
    document = yaml.safe_load(path.read_text())
    document["web"]["merge_window"] = window
    path.write_text(yaml.safe_dump(document))
    with pytest.raises(ValueError, match=rf"web\.merge_window{field} 必须"):
        load_settings(settings.data_dir)


async def test_web_queued_answer_keeps_its_arrival_time(setup_web, monkeypatch):
    settings, password, original, _ = setup_web
    settings = replace(settings, web=replace(settings.web, secure_cookie=False),
                       embedding=replace(settings.embedding, dimensions=2))
    store = MemoryStore(settings.data_dir, settings.embedding)
    conversation = Conversation(
        settings, original.prompt, original.llm, archive=original.archive, retriever=MemoryRetriever(settings, store, None),
    )
    start = int(time())
    key = store.insert(Memory("合成松针标签", "fact", start), (1, 0))
    clock = [start]
    monkeypatch.setattr(web_chat, "time", lambda: clock[0])
    monkeypatch.setattr(inner_conversation, "time", lambda: clock[0])
    async with web_client(settings, conversation) as client:
        await login(client, password)
        async with client.ws_connect("/api/ws") as ws:
            await frame(ws, "ready")
            async with conversation.card_switch_lock:
                await send(ws, "/删除 合成松针标签")
                await send(ws, "好")
                await ws.send_json({"type": "ping"})
                await frame(ws, "pong")
                clock[0] += 1
            await frame(ws, "ack")
            await frame(ws, "message")
            assert (await frame(ws, "message"))["text"].startswith("请选择要删除")
            assert (await frame(ws, "ack"))["ts"] == start
            await frame(ws, "message")
            await frame(ws, "typing")
            assert (await frame(ws, "message"))["text"] == "合成回复"
            await frame(ws, "typing")
            assert store.get(key).state == "active"
            await send(ws, "确认")
            assert (await frame(ws, "ack"))["ts"] == clock[0]
            await frame(ws, "message")
            assert (await frame(ws, "message"))["text"].startswith("已移入回收站")
            assert store.get(key).state == "trash"


def test_web_auth_requires_secret_and_valid_nonempty_hash():
    with pytest.raises(ValueError, match="WEB_SESSION_SECRET"):
        auth.WebAuth("", "")
    with pytest.raises(ValueError, match="web-passwd"):
        auth.WebAuth("invalid", token_urlsafe(32))


@pytest.mark.parametrize("host", ["localhost:8080", "127.0.0.1", "[::1]:8080"])
async def test_passwordless_local_session(passwordless_web, host):
    async with web_client(*passwordless_web) as client:
        headers = {"Host": host}
        response = await client.get("/api/me", headers=headers)
        assert await response.json() == {"user": {"name": "小舟"}, "password": False}
        assert response.cookies[auth.COOKIE_NAME]["max-age"] == str(auth.SESSION_SECONDS)
        assert not (await client.get("/api/me", headers=headers)).cookies
        async with client.ws_connect("/api/ws", headers=headers) as ws:
            assert (await frame(ws, "ready"))["bot_online"]


async def test_passwordless_rejects_remote_host_and_login(passwordless_web):
    async with web_client(*passwordless_web) as client:
        for response in (
            await client.get("/api/me", headers={"Host": "localhost.example.org:8080"}),
            await client.post("/api/login", json={"password": ""}),
        ):
            assert response.status == 401 and not response.cookies
            assert (await response.json())["error"] == {
                "code": "password_required", "message": "还没有设置网页密码，只能在本机打开",
            }


async def test_login_cookie_signature_and_rate_limit(setup_web, monkeypatch):
    settings, password, conversation, _ = setup_web
    clock = [1000.0]
    monkeypatch.setattr(auth, "monotonic", lambda: clock[0])
    async with web_client(settings, conversation) as client:
        assert (await client.post("/api/login", json=[])).status == 400
        for _ in range(auth.MAX_LOGIN_FAILURES):
            response = await client.post("/api/login", json={"password": token_urlsafe(24)})
            assert response.status == 401
            assert (await response.json())["error"]["code"] == "bad_password"
        response = await client.post("/api/login", json={"password": password})
        assert response.status == 429
        assert (await response.json())["error"]["code"] == "rate_limited"
        clock[0] += auth.LOGIN_WINDOW_SECONDS + 1
        cookie = await login(client, password)
        assert cookie["httponly"] and cookie["secure"] and cookie["samesite"] == "Strict" and cookie["path"] == "/"
        response = await client.get("/api/me", cookies={auth.COOKIE_NAME: cookie.value})
        assert response.status == 200
        assert response.headers["Cache-Control"] == "no-store"
        assert await response.json() == {"user": {"name": "小舟"}, "password": True}
        response = await client.get("/api/me", cookies={auth.COOKIE_NAME: cookie.value + "0"})
        assert response.status == 401


async def test_websocket_auth_and_origin(setup_web):
    settings, password, conversation, _ = setup_web
    settings = replace(settings, web=replace(settings.web, secure_cookie=False))
    async with web_client(settings, conversation) as client:
        response = await client.get("/api/me")
        assert response.status == 401
        assert (await response.json())["error"]["code"] == "unauthorized"
        async with client.ws_connect("/api/ws") as ws:
            closed = await ws.receive(timeout=3)
            assert (closed.type, closed.data) == (WSMsgType.CLOSE, 4401)
        await login(client, password)
        settings_origin = str(client.make_url("/").origin())
        async with client.ws_connect("/api/ws", origin=settings_origin) as ws:
            assert (await frame(ws, "ready"))["bot_online"]
        with pytest.raises(WSServerHandshakeError) as error:
            await client.ws_connect("/api/ws", origin="http://foreign.invalid")
        assert error.value.status == 403


@pytest.fixture
def card_import_web(settings, card_document):
    settings = replace(settings, onebot_enabled=False, web=replace(settings.web, secure_cookie=False))
    password = write_credentials(settings)
    init_data_repository(settings.data_dir)
    source = settings.data_dir / "initial.json"
    Card(card_document).export(source)
    update_card(settings.data_dir, source, "initial")
    return settings, password, load_conversation(settings, fake=True)


def card_upload(content, filename="card.json"):
    form = FormData()
    form.add_field("card", content, filename=filename, content_type="application/octet-stream")
    return form


async def test_card_import_requires_login(card_import_web):
    settings, _, conversation = card_import_web
    async with web_client(settings, conversation) as client:
        response = await client.post("/api/cards", data=card_upload(b"{}"))
        assert response.status == 401


async def test_card_import_adds_inactive_card_and_broadcasts_to_all_tabs(card_import_web, card_document):
    settings, password, conversation = card_import_web
    name = "合成新角色"
    document = card_document | {"data": card_document["data"] | {"name": name, "description": "a" * 9000}}
    async with web_client(settings, conversation) as client:
        await login(client, password)
        origin = str(client.make_url("/").origin())
        async with client.ws_connect("/api/ws") as first, client.ws_connect("/api/ws") as second:
            ready = await frame(first, "ready")
            assert await frame(second, "ready") == ready
            response = await client.post("/api/cards", headers={"Origin": origin}, data=card_upload(json.dumps(document)))
            assert response.status == 200
            result = await response.json()
            card_id = result["card"]["id"]
            assert result == {
                "card": {"id": card_id, "name": name}, "created": True,
                "cards": [{"id": card_id, "name": name}, {"id": "initial", "name": card_document["data"]["name"]}],
            }
            assert list_cards(settings.data_dir) == [(card_id, name, False), ("initial", card_document["data"]["name"], True)]
            assert conversation.card_id == ready["active_card"] == "initial"
            for ws in (first, second):
                assert await frame(ws, "cards") == {"type": "cards", "cards": result["cards"]}


async def test_card_import_updates_card_with_same_name(card_import_web, card_document, tmp_path):
    settings, password, conversation = card_import_web
    document = card_document | {
        "spec": "chara_card_v3", "spec_version": "3.0",
        "data": card_document["data"] | {"description": "合成更新"},
    }
    path = tmp_path / "upload.png"
    Card(document).export(path)
    async with web_client(settings, conversation) as client:
        await login(client, password)
        response = await client.post("/api/cards", data=card_upload(path.read_bytes(), path.name))
        assert response.status == 200
        card = {"id": "initial", "name": card_document["data"]["name"]}
        assert await response.json() == {"card": card, "created": False, "cards": [card]}
        assert Card.load(settings.data_dir / "persona/initial/card.json").document == document


async def test_card_import_rejects_invalid_card(card_import_web):
    settings, password, conversation = card_import_web
    async with web_client(settings, conversation) as client:
        await login(client, password)
        response = await client.post("/api/cards", data=card_upload(b"{}"))
        assert response.status == 400
        assert await response.json() == {"error": {"code": "invalid_card", "message": "需要 Character Card V2 或 V3"}}


async def test_card_import_rejects_file_over_10_mb(card_import_web):
    settings, password, conversation = card_import_web
    async with web_client(settings, conversation) as client:
        await login(client, password)
        response = await client.post("/api/cards", data=card_upload(BytesIO(b" " * (10 * 1024 * 1024 + 1))))
        assert response.status == 413


async def test_logout_revokes_cookie_and_all_tabs(setup_web):
    settings, password, conversation, _ = setup_web
    settings = replace(settings, web=replace(settings.web, secure_cookie=False))
    async with web_client(settings, conversation) as client:
        cookie = await login(client, password)
        assert not cookie["secure"]
        async with client.ws_connect("/api/ws") as first, client.ws_connect("/api/ws") as second:
            await frame(first, "ready")
            await frame(second, "ready")
            response = await client.post("/api/logout")
            assert response.status == 204
            assert response.cookies[auth.COOKIE_NAME]["max-age"] == "0"
            for ws in (first, second):
                closed = await ws.receive(timeout=3)
                assert (closed.type, closed.data) == (WSMsgType.CLOSE, 4401)
        assert (await client.get("/api/me", cookies={auth.COOKIE_NAME: cookie.value})).status == 401


async def test_web_send_broadcast_archive_extraction_and_dedupe(setup_web, caplog):
    settings, password, conversation, prompts = setup_web
    settings = replace(settings, web=replace(settings.web, secure_cookie=False))
    archive = conversation.archive
    private_text = "合成私聊用于验证日志过滤"
    caplog.set_level(logging.DEBUG)
    async with web_client(settings, conversation) as client:
        await login(client, password)
        async with client.ws_connect("/api/ws") as first, client.ws_connect("/api/ws") as second:
            ready = await frame(first, "ready")
            assert await frame(second, "ready") == ready
            assert ready == {
                "type": "ready", "user": {"name": "小舟"}, "active_card": "inner",
                "cards": [{"id": "inner", "name": "小雨"}], "bot_online": True,
            }
            client_id = await send(first, private_text)
            ack = await frame(first, "ack")
            assert ack["client_id"] == client_id
            rows = [row for _, _, row in archive.pending_records({})]
            assert rows[0].message_id == ack["id"].removeprefix("web:")
            for ws in (first, second):
                echoed = await frame(ws, "message")
                assert (echoed["role"], echoed["id"], echoed["ts"], echoed["text"]) == (
                    "user", ack["id"], ack["ts"], private_text,
                )
                assert (await frame(ws, "typing"))["on"] is True
                reply = await frame(ws, "message")
                assert (reply["role"], reply["text"]) == ("bot", "合成回复")
                assert (await frame(ws, "typing"))["on"] is False

            await send(second, private_text, client_id=client_id)
            assert await frame(second, "ack") == ack
            await first.send_json({"type": "switch_card", "card_id": "other"})
            assert (await frame(first, "error"))["code"] == "card_switch_unavailable"
            await second.send_json({"type": "ping"})
            assert await frame(second, "pong") == {"type": "pong"}

    # Replaying an unacknowledged client ID after a server restart uses the same archive receipt.
    async with web_client(settings, conversation) as client:
        await login(client, password)
        async with client.ws_connect("/api/ws") as ws:
            await frame(ws, "ready")
            await send(ws, private_text, client_id=client_id)
            assert await frame(ws, "ack") == ack

    rows = [row for _, _, row in archive.pending_records({})]
    assert [(r.platform, r.sender_id, r.is_self) for r in rows] == [
        ("web", settings.owner_id, False), ("web", "inner", True),
    ]
    assert len(prompts) == 1
    assert private_text not in caplog.text and "合成回复" not in caplog.text

    extracted = []

    class ExtractionLLM:
        async def complete(self, messages, *, json_mode=False):
            assert json_mode
            extracted.extend(json.loads(messages[-1]["content"])["messages"])
            return '{"memories":[]}'

    class FakeEmbedder:
        async def embed(self, text):
            return [1.0, 0.0]

    store = MemoryStore(settings.data_dir, EmbeddingSettings(dimensions=2))
    extractor = Extractor(archive, store, settings.owner_id, ExtractionSettings(), ExtractionLLM(), FakeEmbedder())
    assert await extractor.run_pending(force=True) == 0
    assert [(item["message_id"], item["speaker"]) for item in extracted] == [
        (rows[0].message_id, "{{user}}"), (rows[1].message_id, "{{char}}"),
    ]
    assert store.extraction_offsets()


@pytest.mark.parametrize(("command", "state"), [("忘掉", "tombstone"), ("删除", "trash"), ("不对", "superseded")])
async def test_web_receipts_require_confirmation_from_the_same_channel(setup_web, command, state):
    settings, password, original, prompts = setup_web
    settings = replace(
        settings, web=replace(settings.web, secure_cookie=False),
        embedding=replace(settings.embedding, dimensions=2),
    )
    store = MemoryStore(settings.data_dir, settings.embedding)
    retriever = MemoryRetriever(settings, store, None)

    class Embedder:
        async def embed(self, text):
            return [1.0, 0.0]

    conversation = Conversation(
        settings, original.prompt, original.llm, archive=original.archive, retriever=retriever,
        command_embedder=Embedder(),
    )
    now = int(time())
    key = store.insert(Memory("合成栗子标签", "fact", now), (1, 0))
    qq = Message("inner", "qq", "private", settings.owner_id, "reply-from-qq", "好", now, False)
    receipt = f"请选择要{command}的记忆。"

    async with web_client(settings, conversation) as client:
        await login(client, password)
        async with client.ws_connect("/api/ws") as ws:
            await frame(ws, "ready")
            await send(ws, f"/{command} 合成栗子标签")
            await frame(ws, "ack")
            assert (await frame(ws, "message"))["role"] == "user"
            assert (await frame(ws, "message"))["text"].startswith(receipt)
            assert prompts == []

            assert await conversation.respond(qq) == "合成回复"
            for kind in ("message", "typing", "message", "typing"):
                await frame(ws, kind)
            assert store.get(key).state == "active"

            await send(ws, "确认")
            await frame(ws, "ack")
            assert (await frame(ws, "message"))["text"] == "确认"
            assert (await frame(ws, "message"))["role"] == "bot"
            assert store.get(key).state == state

            other = store.insert(Memory("合成石榴标签", "fact", now), (0, 1))
            await conversation.respond(replace(
                qq, text="/忘掉 合成石榴标签", message_id="command-from-qq", ts=int(time()),
            ))
            assert (await frame(ws, "message"))["role"] == "user"
            assert (await frame(ws, "message"))["text"].startswith("请选择要忘掉的记忆。")
            await send(ws, "好")
            for kind in ("ack", "message", "typing", "message", "typing"):
                await frame(ws, kind)
            assert store.get(other).state == "active"
            assert await conversation.respond(replace(
                qq, text="取消", message_id="cancel-on-qq", ts=int(time()),
            )) == "已取消。"

    rows = [row for _, _, row in conversation.archive.pending_records({})]
    assert [row.command for row in rows] == [
        "receipt", "receipt", None, None, "receipt", "receipt", "receipt", "receipt", None, None,
        "receipt", "receipt",
    ]
    assert [prompt[-1]["content"] for prompt in prompts] == ["好", "好"]


async def test_reply_failure_clears_typing_and_logs_only_exception_class(setup_web, caplog):
    settings, password, conversation, _ = setup_web
    settings = replace(settings, web=replace(settings.web, secure_cookie=False))
    private_text = "合成异常内含私聊正文"

    class FailingLLM:
        async def complete(self, messages):
            raise RuntimeError(private_text)

    conversation.llm = FailingLLM()
    async with web_client(settings, conversation) as client:
        await login(client, password)
        async with client.ws_connect("/api/ws") as ws:
            await frame(ws, "ready")
            await send(ws, private_text)
            await frame(ws, "ack")
            await frame(ws, "message")
            assert (await frame(ws, "typing"))["on"] is True
            assert (await frame(ws, "typing"))["on"] is False
            error = await frame(ws, "error")
            assert error["code"] == "reply_failed" and "client_id" not in error
    assert "网页私聊处理失败（RuntimeError）" in caplog.text and private_text not in caplog.text


async def test_history_mixes_channels_filters_and_paginates(setup_web):
    settings, password, conversation, _ = setup_web
    settings = replace(settings, web=replace(settings.web, secure_cookie=False))
    archive = conversation.archive
    ts = int(time()) - 120
    base = Message("inner", "qq", "private", settings.owner_id, "base", "合成记录", ts, False)
    expected = []
    for index in range(55):
        platform = "qq" if index % 3 else "web"
        message = replace(base, platform=platform, message_id=str(index), ts=ts + index // 2)
        archive.append(message)
        expected.append((f"{platform}:{index}", "user"))
    archive.append(replace(base, message_id="late", ts=ts - 1))
    expected.insert(0, ("qq:late", "user"))
    archive.append(replace(base, is_self=True, sender_id="2000", message_id="reply", ts=ts + 50))
    expected.append(("qq:reply", "bot"))
    for index, fields in enumerate((
        {"sender_id": "other"},
        {"chat_type": "group", "is_self": True},
        {"bot": "clone", "is_self": True},
        {"platform": "cli"},
        {"text": settings.qq_system_texts[0]},
    )):
        archive.append(replace(base, message_id=f"excluded-{index}", ts=ts + 100, **fields))

    async with web_client(settings, conversation) as client:
        await login(client, password)
        async with client.ws_connect("/api/ws") as ws:
            await frame(ws, "ready")
            await ws.send_json({"type": "history", "card_id": "inner"})
            recent = await frame(ws, "history")
            assert recent["has_more"] is True
            assert len(recent["messages"]) == 50
            await ws.send_json({"type": "history", "card_id": "inner", "before": recent["messages"][0]["id"]})
            older = await frame(ws, "history")
            assert older["has_more"] is False
            messages = older["messages"] + recent["messages"]
            assert [(item["id"], item["role"]) for item in messages] == expected
            assert all(item["card_id"] == "inner" and "type" not in item for item in messages)
            assert [item["ts"] for item in messages] == sorted(item["ts"] for item in messages)
            await ws.send_json({"type": "history", "card_id": "inner", "before": "qq:missing"})
            assert (await frame(ws, "error"))["code"] == "invalid_cursor"


async def test_managed_card_switch_syncs_tabs_and_keeps_history_per_card(settings, card_document, monkeypatch):
    settings = replace(settings, onebot_enabled=False, web=replace(
        settings.web, enabled=True, secure_cookie=False, merge_window=MergeWindowSettings(enabled=False),
    ))
    password = write_credentials(settings)
    init_data_repository(settings.data_dir)
    for card_id, name in (("alpha", "合成甲"), ("beta", "合成乙")):
        source = settings.data_dir / f"{card_id}.json"
        source.write_text(json.dumps(card_document | {"data": card_document["data"] | {"name": name}}))
        update_card(settings.data_dir, source, card_id)

    # The host clock can step backwards while the two WebSocket connections are established.
    now = int(time())
    monkeypatch.setattr(web_chat, "time", lambda: now)
    monkeypatch.setattr(inner_conversation, "time", lambda: now)
    conversation = load_conversation(settings, fake=True)
    conversation.archive.append(Message(
        "inner", "qq", "private", settings.owner_id, "legacy", "合成旧 QQ 私聊", now - 1, False,
    ))
    started = asyncio.Event()
    finish = asyncio.Event()

    class FakeLLM:
        async def complete(self, messages):
            started.set()
            await finish.wait()
            return "合成回复"

    conversation.llm = FakeLLM()
    async with web_client(settings, conversation) as client:
        await login(client, password)
        async with client.ws_connect("/api/ws") as first, client.ws_connect("/api/ws") as second:
            ready = await frame(first, "ready")
            assert await frame(second, "ready") == ready
            assert ready["active_card"] == "alpha"
            assert ready["cards"] == [{"id": "alpha", "name": "合成甲"}, {"id": "beta", "name": "合成乙"}]
            await send(first, "合成甲的私聊")
            await frame(first, "ack")
            for ws in (first, second):
                assert (await frame(ws, "message"))["card_id"] == "alpha"
                assert (await frame(ws, "typing"))["on"] is True
            await asyncio.wait_for(started.wait(), timeout=3)
            await second.send_json({"type": "switch_card", "card_id": "beta"})
            finish.set()
            for ws in (first, second):
                reply = await frame(ws, "message")
                assert (reply["role"], reply["card_id"]) == ("bot", "alpha")
                assert (await frame(ws, "typing"))["on"] is False
                assert await frame(ws, "card_switched") == {"type": "card_switched", "active_card": "beta"}
            assert list_cards(settings.data_dir) == [("alpha", "合成甲", False), ("beta", "合成乙", True)]
            await second.send_json({"type": "history", "card_id": "beta"})
            assert (await frame(second, "history"))["messages"] == []
            await second.send_json({"type": "history", "card_id": "alpha"})
            assert (await frame(second, "error"))["code"] == "inactive_card"
            await send(second, "合成乙的私聊")
            await frame(second, "ack")
            for ws in (first, second):
                assert (await frame(ws, "message"))["card_id"] == "beta"
                await frame(ws, "typing")
                assert (await frame(ws, "message"))["card_id"] == "beta"
                await frame(ws, "typing")
            await first.send_json({"type": "switch_card", "card_id": "alpha"})
            for ws in (first, second):
                assert (await frame(ws, "card_switched"))["active_card"] == "alpha"
            await first.send_json({"type": "history", "card_id": "alpha"})
            messages = (await frame(first, "history"))["messages"]
            assert [item["text"] for item in messages] == ["合成旧 QQ 私聊", "合成甲的私聊", "合成回复"]


            await send(first, "/切换 beta")
            await frame(first, "ack")
            for ws in (first, second):
                assert (await frame(ws, "message"))["text"] == "/切换 beta"
                receipt = await frame(ws, "message")
                assert receipt["card_id"] == "alpha" and receipt["text"].startswith("已切换到")
                assert (await frame(ws, "card_switched"))["active_card"] == "beta"
            rows = [row for _, _, row in conversation.archive.pending_records({})]
            assert [(row.card_id, row.command) for row in rows[-2:]] == [("alpha", "receipt"), ("alpha", "receipt")]


async def test_qq_and_web_share_live_context_and_restart_history(setup_web):
    settings, password, conversation, prompts = setup_web
    settings = replace(settings, web=replace(settings.web, secure_cookie=False))
    qq_message = Message("inner", "qq", "private", settings.owner_id, "1", "合成 QQ 私聊", int(time()), False)

    async def deliver(reply):
        return "2"

    async with web_client(settings, conversation) as client:
        await login(client, password)
        async with client.ws_connect("/api/ws") as ws:
            await frame(ws, "ready")
            await conversation.respond(qq_message, deliver=deliver, reply_sender_id="2000")
            assert (await frame(ws, "message"))["id"] == "qq:1"
            assert (await frame(ws, "typing"))["on"] is True
            assert (await frame(ws, "message"))["id"] == "qq:2"
            assert (await frame(ws, "typing"))["on"] is False
            await send(ws, "合成网页私聊")
            for kind in ("ack", "message", "typing", "message", "typing"):
                await frame(ws, kind)
    assert [item["content"] for item in prompts[-1] if item["role"] == "user"][-2:] == [
        "合成 QQ 私聊", "合成网页私聊",
    ]
    restored = Conversation(settings, conversation.prompt, conversation.llm, archive=conversation.archive)
    await restored.respond(replace(qq_message, message_id="3", text="合成后续私聊"))
    assert [item["content"] for item in prompts[-1] if item["role"] == "user"][-3:] == [
        "合成 QQ 私聊", "合成网页私聊", "合成后续私聊",
    ]


async def test_static_assets(setup_web):
    settings, _, conversation, _ = setup_web
    async with web_client(settings, conversation) as client:
        page = await client.get("/")
        assert page.status == 200 and 'data-slot="hero-lede"' in await page.text()
        for path in ("/", *(f"/{name}" for name in STATIC_FILES)):
            async with client.get(path) as response:
                assert response.status == 200
                assert response.headers["Cache-Control"] == "no-cache"
                last_modified = response.headers["Last-Modified"]
                await response.read()
            async with client.get(path, headers={"If-Modified-Since": last_modified}) as response:
                assert response.status == 304
                assert response.headers["Cache-Control"] == "no-cache"
                assert await response.read() == b""
        assert (await client.get("/.env")).status == 404


async def test_serve_cli_can_run_web_without_onebot(settings):
    password = write_credentials(settings)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    config_path = settings.data_dir / "config.yaml"
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config["onebot"] = {"enabled": False}
    config["web"].update(enabled=True, port=port, secure_cookie=False)
    config["web"]["merge_window"] = {"quiet_wait_seconds": 0.25, "continue_wait_seconds": 0.25}
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    logs = settings.data_dir / "serve.log"
    with logs.open("w", encoding="utf-8") as output:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "app", "serve", "--fake",
            "--card", str(ROOT / "evals" / "fixtures" / "test_card.json"),
            "--data-dir", str(settings.data_dir),
            cwd=ROOT, stdout=output, stderr=output,
        )
        try:
            url = f"http://127.0.0.1:{port}"
            async with ClientSession(cookie_jar=CookieJar(unsafe=True)) as client, asyncio.timeout(10):
                while True:
                    try:
                        response = await client.get(url + "/")
                    except OSError:
                        assert process.returncode is None
                        await asyncio.sleep(0.05)
                    else:
                        assert response.status == 200
                        await response.read()
                        break
                async with client.post(url + "/api/login", json={"password": password}) as response:
                    assert response.status == 200
                async with client.ws_connect(url + "/api/ws") as ws:
                    await frame(ws, "ready")
                    first = await send(ws, "合成启动流程")
                    second = await send(ws, "合成后续消息")
                    for client_id in (first, second):
                        assert (await frame(ws, "ack"))["client_id"] == client_id
                        assert (await frame(ws, "message"))["role"] == "user"
                    await frame(ws, "typing")
                    assert (await frame(ws, "message"))["role"] == "bot"
                    await frame(ws, "typing")
        finally:
            if process.returncode is None:
                process.terminate()
            await process.wait()
    logged = logs.read_text(encoding="utf-8")
    assert "网页服务已监听" in logged
    assert "OneBot" not in logged and "合成启动流程" not in logged
