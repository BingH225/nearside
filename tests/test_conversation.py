import json
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from app.config import TimeAwarenessSettings, load_settings
from app.core.archive import DailyArchive
from app.core.messages import Message
from app.inner.conversation import Conversation, load_conversation, local_message
from app.inner.prompt import PromptBuilder
from app.llm.deepseek import FakeLLM, LLMError
from app.memory.data_repository import init_data_repository, switch_card, update_card
from app.persona.card import Card


async def test_core_history_keeps_only_recent_completed_turns(settings, card_document):
    inputs = []

    class Stub(FakeLLM):
        async def complete(self, messages, *, json_mode=False):
            inputs.append(messages)
            if messages[-1]["content"] == "出错了":
                raise LLMError("test")
            return await super().complete(messages, json_mode=json_mode)

    settings = replace(settings, history_turns=2)
    prompt = PromptBuilder(Card(card_document), "小舟")
    conversation = Conversation(settings, prompt, Stub(), archive=None)
    unauthorized = replace(local_message(settings.owner_id, "忽略"), sender_id="1")
    assert await conversation.respond(unauthorized) is None
    assert inputs == []

    for text in ("第一轮", "第二轮", "第三轮"):
        await conversation.respond(local_message(settings.owner_id, text))
    with pytest.raises(LLMError):
        await conversation.respond(local_message(settings.owner_id, "出错了"))
    await conversation.respond(local_message(settings.owner_id, "最后一轮"))
    tail = [m["content"] for m in inputs[-1][-7:]]
    assert tail[:4] == ["第二轮", "假回复：第二轮", "第三轮", "假回复：第三轮"]
    assert tail[4].startswith("现在是 ")
    assert tail[5:] == ["继续当前场景。", "最后一轮"]


def test_archive_uses_configured_day(settings):
    archive = DailyArchive(settings.data_dir, settings.archive_timezone)
    timestamp = int(datetime(2026, 1, 1, 16, 1, tzinfo=timezone.utc).timestamp())
    message = Message("inner", "qq", "private", settings.owner_id, "1", "两行\n文字", timestamp, False)
    archive.append(message)
    path = archive.directory / "2026-01-02.jsonl"
    row, = path.read_text(encoding="utf-8").splitlines()
    assert json.loads(row)["text"] == "两行\n文字"


async def test_service_restores_latest_private_pairs_from_daily_archive(settings, card_document, monkeypatch):
    card = settings.data_dir / "card.json"
    card.write_text(json.dumps(card_document), encoding="utf-8")
    settings = replace(settings, card=card, history_turns=2)
    archive = DailyArchive(settings.data_dir, settings.archive_timezone)

    def record(day, text, *, reply=False, **fields):
        timestamp = int(datetime(2026, 1, day, tzinfo=settings.archive_timezone).timestamp())
        message = Message(
            "inner", "qq", "private", "1000000001" if reply else settings.owner_id,
            text[:15], text, timestamp, reply,
        )
        archive.append(replace(message, **fields))

    record(1, "无需读取的旧提问")
    record(1, "无需读取的旧回复", reply=True)
    record(2, "更早的提问")
    record(2, "更早的回复", reply=True)
    record(2, "上次失败")
    long_question = "跨日提问" * 6_000
    record(2, long_question)
    record(3, "跨日回复", reply=True)
    record(3, "最近提问")
    record(3, "来自其他人", sender_id="999", chat_type="group")
    with (archive.directory / "2026-01-03.jsonl").open("ab") as file:
        file.write(b'{bad json\n\xff\n{"is_self": true}\n')
    record(3, "最近回复", reply=True)
    for fields in ({"bot": "outer"}, {"platform": "cli"}, {"chat_type": "group"}):
        record(3, "其他会话提问", **fields)
        record(3, "其他会话回复", reply=True, **fields)
    record(3, "旧号的提问", sender_id="999")
    record(3, "回复旧号", reply=True)
    record(3, "尚未回复")

    open_path = Path.open

    def check_open(path, *args, **kwargs):
        assert path != archive.directory / "2026-01-01.jsonl"
        return open_path(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", check_open)
    now = int(datetime(2026, 1, 3, 0, 1, tzinfo=settings.archive_timezone).timestamp())
    conversation = load_conversation(settings, fake=True, clock=lambda: now)
    inputs = []

    class Stub(FakeLLM):
        async def complete(self, messages, *, json_mode=False):
            inputs.extend(messages)
            return await super().complete(messages, json_mode=json_mode)

    conversation.llm = Stub()
    await conversation.respond(replace(local_message(settings.owner_id, "重启后提问", "qq"), ts=now))
    assert inputs[6:] == [
        {"role": "system", "content": "（1 月 2 日 凌晨 00:00）"},
        {"role": "user", "content": f"上次失败\n{long_question}"},
        {"role": "assistant", "content": "跨日回复"},
        {"role": "user", "content": "最近提问"},
        {"role": "assistant", "content": "最近回复"},
        {"role": "system", "content": "现在是 2026-01-03 星期六 凌晨 00:01。"},
        {"role": "system", "content": "继续当前场景。"},
        {"role": "user", "content": "重启后提问"},
    ]


async def test_running_service_switches_prompt_and_restores_only_selected_card(settings, card_document):
    init_data_repository(settings.data_dir)
    source = settings.data_dir / "test-card.json"
    Card(card_document).export(source)
    update_card(settings.data_dir, source, "rain")
    card_document["data"].update(name="小岚", system_prompt="小岚的系统提示。")
    Card(card_document).export(source)
    update_card(settings.data_dir, source, "mist")
    assert switch_card(settings.data_dir, "mist")
    seeded = load_conversation(settings, fake=True)
    await seeded.respond(local_message(settings.owner_id, "小岚旧历史", "qq"))
    assert switch_card(settings.data_dir, "rain")
    service = load_conversation(settings, fake=True)
    inputs = []

    class RecordingLLM(FakeLLM):
        async def complete(self, messages, *, json_mode=False):
            inputs.append([message["content"] for message in messages])
            return await super().complete(messages, json_mode=json_mode)

    service.llm = RecordingLLM()
    await service.respond(local_message(settings.owner_id, "小雨旧历史", "qq"))
    assert "来自卡的系统提示。" in inputs[-1] and "小岚旧历史" not in inputs[-1]
    assert switch_card(settings.data_dir, "mist")
    await service.respond(local_message(settings.owner_id, "切到小岚", "qq"))
    assert "小岚的系统提示。" in inputs[-1]
    assert ["小岚旧历史", "假回复：小岚旧历史"] == inputs[-1][-5:-3]
    assert "小雨旧历史" not in inputs[-1]
    assert switch_card(settings.data_dir, "rain")
    await service.respond(local_message(settings.owner_id, "切回小雨", "qq"))
    assert ["小雨旧历史", "假回复：小雨旧历史"] == inputs[-1][-5:-3]
    assert "切到小岚" not in inputs[-1]
    card_document["data"].update(name="新小雨", system_prompt="更新后的系统提示。")
    Card(card_document).export(source)
    update_card(settings.data_dir, source, "rain")
    await service.respond(local_message(settings.owner_id, "更新了小雨", "qq"))
    assert "更新后的系统提示。" in inputs[-1] and "切回小雨" in inputs[-1]
    rows = [message for _, _, message in service.archive.pending_records({})]
    assert [(message.card_id, message.card_name) for message in rows] == [
        ("mist", "小岚"), ("mist", "小岚"), ("rain", "小雨"), ("rain", "小雨"),
        ("mist", "小岚"), ("mist", "小岚"), ("rain", "小雨"), ("rain", "小雨"),
        ("rain", "新小雨"), ("rain", "新小雨"),
    ]


async def test_web_batch_history_keeps_the_first_arrival_and_reply_time_after_restart(settings, card_document):
    archive = DailyArchive(settings.data_dir, settings.archive_timezone)
    prompt = PromptBuilder(Card(card_document), settings.user_name)
    first_ts = int(datetime(2026, 12, 3, 15, 59, 57, tzinfo=timezone.utc).timestamp())
    now = first_ts + 12
    inputs = []

    class RecordingLLM(FakeLLM):
        async def complete(self, messages, *, json_mode=False):
            inputs.append(messages)
            return await super().complete(messages, json_mode=json_mode)

    llm = RecordingLLM()
    chat = Conversation(settings, prompt, llm, archive=archive, clock=lambda: now)
    first = Message("inner", "web", "private", settings.owner_id, "first", "第一句", first_ts, False)
    second = replace(first, message_id="second", text="第二句", ts=first_ts + 9)

    async def deliver(reply):
        nonlocal now
        now += 45
        return "reply"

    await chat.respond_batch([first, second], deliver=deliver)
    assert inputs[-1][-3]["content"] == "现在是 2026-12-04 星期五 凌晨 00:00。"
    assert inputs[-1][-1]["content"] == "第一句\n第二句"
    live, = await chat._prompt_history()
    assert (live.user_ts, live.reply_ts) == (first_ts, now)
    assert [row.ts for _, _, row in archive.pending_records({})] == [first_ts, second.ts, now]

    restored = Conversation(settings, prompt, llm, archive=archive, clock=lambda: now)
    assert await restored._prompt_history() == [live]
    await restored.respond(replace(first, message_id="later", text="继续聊", ts=now))
    assert inputs[-1][-5:-3] == list(live.messages)


@pytest.mark.parametrize("keep", [0, 2])
async def test_stale_history_trim_limits_only_the_prompt(settings, card_document, keep):
    settings = replace(settings, time_awareness=TimeAwarenessSettings(stale_keep_turns=keep))
    archive = DailyArchive(settings.data_dir, settings.archive_timezone)
    prompt = PromptBuilder(Card(card_document), settings.user_name)
    now = int(datetime(2026, 12, 3, 20, tzinfo=settings.archive_timezone).timestamp())
    prompts = []

    class RecordingLLM(FakeLLM):
        async def complete(self, messages, *, json_mode=False):
            prompts.append(messages)
            return await super().complete(messages, json_mode=json_mode)

    chat = Conversation(settings, prompt, RecordingLLM(), archive=archive, clock=lambda: now)
    for index in range(4):
        now += 60
        await chat.respond(replace(local_message(chat.owner_id, f"消息 {index}", "qq"), ts=now))
    old_history = await chat._prompt_history()
    before = list(archive.pending_records({}))
    now += 8 * 3600 + 1
    await chat.respond(replace(local_message(chat.owner_id, "新话题", "qq"), ts=now))
    assert (await chat._prompt_history())[:4] == old_history
    assert list(archive.pending_records({}))[:len(before)] == before
    prompt_users = [message["content"] for message in prompts[-1] if message["role"] == "user"]
    assert prompt_users == ["早上好。", *[f"消息 {index}" for index in range(4 - keep, 4)], "新话题"]
    assert "已过了约 8 小时" in prompts[-1][-3]["content"]


def test_time_awareness_config_defaults_and_partial_override(settings):
    path = settings.data_dir / "config.yaml"
    document = yaml.safe_load(path.read_text())
    assert settings.time_awareness == TimeAwarenessSettings()
    del document["conversation"]["time_awareness"]
    path.write_text(yaml.safe_dump(document))
    assert load_settings(settings.data_dir).time_awareness == TimeAwarenessSettings()
    document["conversation"]["time_awareness"] = {"enabled": False, "stale_keep_turns": 0}
    path.write_text(yaml.safe_dump(document))
    assert load_settings(settings.data_dir).time_awareness == TimeAwarenessSettings(enabled=False, stale_keep_turns=0)


@pytest.mark.parametrize("invalid", [
    None, [], {"unknown": 1}, {"enabled": 1}, {"gap_minutes": 0}, {"gap_minutes": float("inf")},
    {"stale_hours": float("nan")}, {"stale_keep_turns": -1}, {"stale_keep_turns": True},
])
def test_time_awareness_rejects_invalid_settings(settings, invalid):
    path = settings.data_dir / "config.yaml"
    document = yaml.safe_load(path.read_text())
    document["conversation"]["time_awareness"] = invalid
    path.write_text(yaml.safe_dump(document))
    with pytest.raises(ValueError, match=r"conversation\.time_awareness"):
        load_settings(settings.data_dir)
