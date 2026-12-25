import asyncio
import json
from dataclasses import replace

from app.core.live_dialogue import LiveDialogue, models
from app.inner.conversation import load_conversation
from app.llm.deepseek import DeepSeek
from app.memory.data_repository import init_data_repository, update_card
from test_clone import change_config, clone_dir
from test_clone_assistant import Clock, conversation
from test_clone_visitors import visitor_dir, advance, start, send, read, running
from test_clone_web import connect, login, password_hash, receive
from test_web import frame, login as login_private, send as send_private, web_client, write_credentials


def choice(*lines, action="keep", gate="open", topic=""):
    return json.dumps(dict(action=action, lines=list(lines), gate=gate, topic=topic))


async def wait_for(predicate):
    async with asyncio.timeout(4):
        while not predicate():
            await asyncio.sleep(.01)


class Script:
    def __init__(self, *answers):
        self.answers = iter(answers)
        self.prompts = []

    async def complete(self, messages, *, json_mode):
        assert json_mode
        self.prompts.append(messages)
        return next(self.answers)


def test_pro_and_flash_use_separate_settings():
    flash, pro = models(DeepSeek("https://example.invalid", "base", 1, "synthetic"))
    assert flash.model == "deepseek-flash" and not flash.thinking
    assert pro.model == "deepseek-v4-pro" and pro.thinking


async def test_pro_interrupts_typing_and_hold_requires_fresh_input():
    result = asyncio.Event()
    sent, errors = [], []
    flash = Script(choice("旧稿", action="think", topic="候选"), choice(gate="hold"),
                   choice("不可投递"), choice("新稿", gate="release"))

    class Pro:
        async def complete(self, messages, *, json_mode):
            await result.wait()
            return '{"idea":"后台新建议"}'

    async def prompt():
        return [{"role": "user", "content": "合成场景"}]

    state = LiveDialogue(flash, prompt, sent.append, lambda _: None, lambda: errors.append(1),
                         settle=0, duration=lambda line, **kw: 10 if line == "旧稿" else .01)
    state.pro = Pro()
    state.receive("想个说法")
    await wait_for(lambda: state.is_typing)
    result.set()
    await wait_for(lambda: not state.busy)
    assert state.held and not sent and not errors
    assert json.loads(flash.prompts[1][-1]["content"])["idea"] == "后台新建议"
    state.receive("嗯")
    await wait_for(lambda: not state.busy)
    assert not sent
    state.receive("可以发了")
    await wait_for(lambda: not state.busy)
    assert sent == ["新稿"] and not errors
    await state.close()


async def test_switch_cancels_private_draft_and_isolates_cards(settings, card_document):
    settings = replace(settings, onebot_enabled=False, web=replace(
        settings.web, enabled=True, async_replies=True, secure_cookie=False))
    password = write_credentials(settings)
    init_data_repository(settings.data_dir)
    for key in ("alpha", "beta"):
        source = settings.data_dir / f"{key}.json"
        source.write_text(json.dumps(card_document | {"data": card_document["data"] | {"name": key}}))
        update_card(settings.data_dir, source, key)
    chat = load_conversation(settings, fake=True)
    chat.llm = Script(choice("绝对不可以发出"), choice("嗯"))
    async with web_client(settings, chat) as client:
        await login_private(client, password)
        async with client.ws_connect("/api/ws") as ws:
            assert (await frame(ws, "ready"))["active_card"] == "alpha"
            await send_private(ws, "私聊测试甲")
            await frame(ws, "ack")
            await frame(ws, "message")
            assert (await frame(ws, "typing"))["on"]
            await ws.send_json({"type": "switch_card", "card_id": "beta"})
            assert not (await frame(ws, "typing"))["on"]
            assert (await frame(ws, "card_switched"))["active_card"] == "beta"
            await send_private(ws, "私聊测试乙")
            await frame(ws, "ack")
            await frame(ws, "message")
            assert (await frame(ws, "typing"))["on"]
            assert not (await frame(ws, "typing"))["on"]
            reply = await frame(ws, "message")
            assert reply["text"] == "嗯" and reply["card_id"] == "beta"
            assert "私聊测试甲" not in json.dumps(chat.llm.prompts[-1], ensure_ascii=False)
            await ws.send_json({"type": "switch_card", "card_id": "alpha"})
            await frame(ws, "card_switched")
            await ws.send_json({"type": "history", "card_id": "alpha"})
            assert [m["role"] for m in (await frame(ws, "history"))["messages"]] == ["user"]


async def test_live_visitors_can_interrupt_and_only_see_approved_material(visitor_dir, password_hash):
    change_config(visitor_dir, web={"async_replies": True})
    folder = visitor_dir / "public"
    folder.mkdir(exist_ok=True)
    (folder / "approved-profile.md").write_text("允许的合成项目")
    (folder / "facts.md").write_text("未经批准的资料")
    (folder / "bio.json").write_text('{"contact-lead":"被排除的联系方式"}')
    llm = Script(choice("旧内容不会发出去"), choice("改口", "收到"), choice("另一位"))
    clock = Clock()
    chat = conversation(visitor_dir, llm, clock)
    async with running(chat, password_hash) as (server, client):
        first, cookie = await start(client)
        response = await send(client, cookie.value, "one", "第一位访客的私聊")
        assert (await response.json())["pending"]
        state = chat.visitors.streams[first["visitor_id"]].live
        await wait_for(lambda: state.is_typing)
        advance(clock, seconds=4)
        state.duration = lambda text, **kwargs: .03
        assert (await (await send(client, cookie.value, "two", "改口")).json())["remaining"] == 28
        await wait_for(lambda: not state.busy)
        data = await read(client, cookie.value)
        assert not data["pending"] and not data["failed"]
        assert [m["text"] for m in data["messages"]] == ["第一位访客的私聊", "改口", "改口", "收到"]
        await send(client, cookie.value, "two", "改口")
        assert (await read(client, cookie.value))["remaining"] == 28
        await chat.visitors.flush_archive()
        second, other = await start(client, ip="192.0.2.10")
        await send(client, other.value, "x", "另一个合成场景")
        await wait_for(lambda: len(llm.prompts) == 3)
        prompt = json.dumps(llm.prompts[-1], ensure_ascii=False)
        assert "允许的合成项目" in prompt and "第一位访客的私聊" not in prompt
        assert "被排除的联系方式" not in prompt and "未经批准的资料" not in prompt
        assert not chat.history and chat.visitors.streams[second["visitor_id"]].live.tools is None
        assert state.before_decision is None and len(llm.prompts) == 3


async def test_clone_owner_can_replace_pending_bubble_and_restore_history(visitor_dir, password_hash):
    change_config(visitor_dir, web={"async_replies": True})
    llm = Script(choice("旧稿"), choice("第一句", "第二句"))
    chat = conversation(visitor_dir, llm)
    async with running(chat, password_hash) as (server, client):
        cookie = await login(client)
        async with await connect(client, cookie.value) as ws:
            await send_private(ws, "周六")
            await receive(ws, "ack")
            assert (await receive(ws, "typing"))["on"]
            server.replies.live.duration = lambda text, **kwargs: .02
            await send_private(ws, "改成周日")
            await receive(ws, "ack")
            await wait_for(lambda: not server.replies.live.busy)
            assert chat.history[-1].turn[1]["content"] == "第一句\n第二句"
    restored = conversation(visitor_dir, restore_history=True)
    assert restored.history[-1].turn[1]["content"] == "第一句\n第二句"
