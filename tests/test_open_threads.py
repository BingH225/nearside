"""Synthetic private chats. Exercise the real sender, storage and command paths."""
import asyncio
import json

import pytest

from app.inner.conversation import CardChangedError, PrivateReplies, load_conversation, local_message
from app.memory.store import Memory
from test_chat_commands import setup, send
from test_live_dialogue import Script, choice, wait_for


PROMISE = "等我把两张底片都冲出来，咱俩挑一张做封面"
LAST = "第二张也好了"


def decide(thread, *lines, **kwargs):
    return json.dumps({**json.loads(choice(*lines, **kwargs)), "thread": thread})


def private(chat, *outputs):
    chat.llm = Script(*outputs)
    reply = PrivateReplies(chat, lambda _: None, lambda: pytest.fail("live reply failed"))
    reply.live.settle = 0
    reply.live.duration = lambda *a, **kw: 0
    return reply


async def turn(reply, text):
    reply.receive(local_message(reply.chat.owner_id, text, platform="web"))
    await wait_for(lambda: not reply.live.busy)
    return json.loads(reply.live.flash.prompts[-1][-1]["content"])


@pytest.mark.parametrize("cancel", [False, True])
async def test_identical_last_turn_after_restart_depends_on_intermediate_state(setup, cancel):
    settings, store, chat, _, _ = setup
    reply = private(chat, decide({"wait": PROMISE}, "好"), choice("先收好"),
                    decide({"drop": 1}, "行") if cancel else choice("好呀"))
    assert (await turn(reply, PROMISE))["threads"] == {}
    assert (await turn(reply, "第一张好了"))["threads"] == {"1": PROMISE}
    await turn(reply, "不用挑了，封面定了" if cancel else "封面还没定")
    await reply.live.close()

    # No previous turns in the window. Only the contract can distinguish the pair.
    new = load_conversation(settings, fake=True, restore_history=False)
    reply = private(new, decide({"resume": 1, "line": 1}, "嗯" if cancel else "一块儿选吧"))
    state = await turn(reply, LAST)
    assert state["incoming"] == [LAST]
    assert state["threads"] == ({} if cancel else {"1": PROMISE})
    assert not store.open_threads(chat.card_id)
    await reply.live.close()


async def test_interruption_before_relevant_bubble_keeps_promise(setup):
    _, store, chat, _, _ = setup
    store.keep_thread(chat.card_id, "source", PROMISE)
    resume = {"resume": 1, "line": 2}
    reply = private(chat, decide(resume, "收到", "旧稿"), choice("嗯"),
                    decide(resume, "看到了", "第二张留白更好"))
    reply.live.duration = lambda text, **kw: 60 if text == "旧稿" else 0
    reply.receive(local_message(chat.owner_id, LAST, "web"))
    await wait_for(lambda: reply.outputs == ["收到"])
    assert (await turn(reply, "等等，传错了"))["threads"] == {"1": PROMISE}
    assert store.open_threads(chat.card_id) == {1: PROMISE}
    await turn(reply, "这次对了")
    assert reply.outputs == ["看到了", "第二张留白更好"]
    assert store.open_threads(chat.card_id) == {}
    await reply.live.close()


@pytest.mark.parametrize(("revised", "kept"), [
    (["一块儿选吧"], True), (["一块儿选吧", "先看第二张"], True), (["先不急"], False), ([], False),
])
async def test_background_revision_settles_the_promise_only_with_its_bubble(setup, revised, kept):
    _, store, chat, _, _ = setup
    store.keep_thread(chat.card_id, "source", PROMISE)
    reply = private(chat, decide({"resume": 1, "line": 1}, "一块儿选吧", action="think", topic="选哪张"),
                    choice(*revised), choice("一块儿选吧"))
    reply.live.duration = lambda *a, **kw: 0 if len(reply.live.flash.prompts) > 1 else 60
    reply.live.pro = Script('{"idea":"第二张"}')
    state = await turn(reply, LAST)
    assert state["trigger"] == "后台结果" and "threads" not in state
    assert reply.outputs == revised
    assert store.open_threads(chat.card_id) == ({} if kept else {1: PROMISE})
    # The same words in a later draft must not settle a promise the character has not declared again.
    await turn(reply, "嗯")
    assert store.open_threads(chat.card_id) == ({} if kept else {1: PROMISE})
    await reply.live.close()


@pytest.mark.parametrize("change", [{"drop": "1"}, {"resume": "1", "line": 1}])
async def test_thread_ids_may_be_copied_as_the_strings_shown_in_the_prompt(setup, change):
    _, store, chat, _, _ = setup
    store.keep_thread(chat.card_id, "source", PROMISE)
    reply = private(chat, decide(change, "好"))
    assert (await turn(reply, LAST))["threads"] == {"1": PROMISE}
    assert not store.open_threads(chat.card_id)
    await reply.live.close()


async def test_only_fresh_owner_quotes_survive_and_ids_are_strict(setup):
    _, store, chat, _, _ = setup
    secret = "测试收件箱 demo@example.invalid"
    invalid = [{"wait": PROMISE}, {"wait": secret}, {"wait": "长" * 201}, {"wait": " "},
               {"wait": 1}, {"wait": "过期"}, {"wait": PROMISE, "drop": 1}, {"wait": PROMISE}]
    reply = private(chat, *(decide(item) for item in invalid),
                    decide({"wait": PROMISE}, "行"), decide({"drop": True}),
                    decide({"drop": 123}), decide({"drop": "123"}), decide({"drop": "一"}),
                    decide({"resume": 1, "line": 1}, "未发", gate="hold"))
    with pytest.raises(CardChangedError):
        reply.receive(local_message("陌生人", PROMISE, "web"))
    for text in ["过期", secret, "长" * 201, " ", "1", "别的事", PROMISE, PROMISE + "。算了，取消。"]:
        await turn(reply, text)
    assert not store.open_threads(chat.card_id)
    await turn(reply, PROMISE)
    for _ in range(5):
        await turn(reply, "插问")
    assert store.open_threads(chat.card_id) == {1: PROMISE}
    await reply.live.close()


async def test_late_model_response_after_new_input_cannot_create_a_thread(setup):
    _, store, chat, _, _ = setup

    class Late(Script):
        async def complete(self, messages, **kwargs):
            if self.prompts:
                return await super().complete(messages, **kwargs)
            self.prompts.append(messages)
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return decide({"wait": PROMISE})

    reply = private(chat)
    reply.live.flash = Late(choice("好"))
    reply.receive(local_message(chat.owner_id, PROMISE, "web"))
    await wait_for(lambda: reply.live.flash.prompts)
    await turn(reply, "刚才那句发错了")
    assert not store.open_threads(chat.card_id)
    await reply.live.close()


async def test_bounded_per_card_receipts_and_suppressed_archive_sources(setup):
    _, store, chat, _, now = setup
    card = chat.card_id
    store.keep_thread("mist", "other", "另一张卡的约定")
    for i in range(5):
        store.keep_thread(card, str(i), PROMISE + str(i))
    store.keep_thread(card, "2", "重复来源")
    store.keep_thread(card, "other-source", PROMISE + "3")
    assert list(store.open_threads(card).values()) == [PROMISE + str(i) for i in range(1, 5)]
    assert await send(setup, "/放下 1") == "没有这件事。可以用 /未完 查看编号。"
    assert store.open_threads("mist") == {1: "另一张卡的约定"}
    assert await send(setup, "/放下 3", "closed") == "已放下这件事。"
    key = store.insert(Memory("测试", "fact", now, source_msg_ids=("2", "3")), (1, 0))
    store.remove_memory(key, "trash", now, [])
    store.keep_thread(card, "3", "禁止重新记起")
    assert await send(setup, "/未完", "which") == f"6. {PROMISE}4"


async def test_correcting_a_memory_closes_only_the_thread_from_its_source(setup):
    _, store, chat, _, now = setup
    store.keep_thread(chat.card_id, "plan", "等周六看完展，咱俩挑明信片")
    store.keep_thread(chat.card_id, "other", PROMISE)
    store.insert(Memory("周六看展", "plan", now, source_msg_ids=("plan",)), (1, 0))
    assert "1. 周六看展" in await send(setup, "/不对 看展改成周日", "correction")
    assert (await send(setup, "是", "confirm")).startswith("已纠正")
    assert store.open_threads(chat.card_id) == {2: PROMISE}


async def test_storage_failure_degrades_to_plain_chat_without_leaking_quote(setup, monkeypatch, caplog):
    _, _, chat, _, _ = setup
    reply = private(chat, decide({"wait": PROMISE}, "好"))

    def broken(*args):
        raise OSError(PROMISE)

    monkeypatch.setattr(chat.retriever.store, "open_threads", broken)
    assert "threads" not in await turn(reply, PROMISE)
    assert reply.outputs == ["好"] and PROMISE not in caplog.text
    await reply.live.close()
