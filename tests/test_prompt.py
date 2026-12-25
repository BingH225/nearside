import json
from dataclasses import replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.inner.conversation import load_prompt
from app.config import TimeAwarenessSettings
from app.inner.prompt import PromptBuilder, TimedTurn
from app.persona.card import Card
from app.persona.lorebook import Lorebook
from app.persona.preset import Preset


def timestamped_turn(label, at):
    return TimedTurn((
        {"role": "user", "content": label},
        {"role": "assistant", "content": f"回复{label}"},
    ), int(at.timestamp()), int(at.timestamp()) + 60)


@pytest.mark.parametrize("post_depth", [None, 0, 2])
def test_time_hint_preserves_preset_post_history_and_world_book_depth(tmp_path, card_document, post_depth):
    card_document["data"]["post_history_instructions"] = "卡片补充 {{original}}"
    post = {"identifier": "jailbreak", "content": "预设原文"}
    if post_depth is not None:
        post.update(injection_position=1, injection_depth=post_depth)
    path = tmp_path / "preset.json"
    path.write_text(json.dumps({"prompts": [
        {"identifier": "deep", "injection_position": 1, "injection_depth": 2, "content": "深度注入"},
        {"identifier": "tail", "injection_position": 1, "injection_depth": 0, "content": "末尾注入"},
        post,
    ]}), encoding="utf-8")
    book = Lorebook.from_dict({"entries": [
        {"constant": True, "position": 4, "depth": 1, "content": "深度世界书"},
    ]})
    builder = PromptBuilder(Card(card_document), "小舟", books=(book,), preset=Preset.load(path))
    now = datetime(2026, 12, 4, 17, 40, tzinfo=ZoneInfo("Asia/Shanghai"))
    history = [timestamped_turn("旧提问", now - timedelta(hours=3, minutes=1))]
    messages = builder.build(history, "当前消息", now=now)[6:]
    time_hint = "现在是 2026-12-04 星期五 傍晚 17:40。距离上次聊天已过了约 3 小时。上文是那时聊的，先接住对方现在的话。"
    expected = ["（12 月 4 日 下午 14:39）", "旧提问", "深度世界书", "深度注入", "回复旧提问", "当前消息", "末尾注入"]
    expected.insert({None: 5, 0: 5, 2: 4}[post_depth], time_hint)
    expected.insert({None: 6, 0: 8, 2: 5}[post_depth], "卡片补充 预设原文")
    assert [message["content"] for message in messages] == expected
    assert next(message for message in messages if message["content"] == time_hint)["role"] == "system"


def test_history_separators_mark_every_long_gap_and_use_strict_threshold():
    builder = PromptBuilder(Card({"spec": "chara_card_v2", "data": {"name": "合成角色"}}), "小舟")
    now = datetime(2026, 12, 4, 22, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    times = (10, 14, 17, 18, 20)
    history = [timestamped_turn(str(hour), now.replace(hour=hour, minute=0)) for hour in times]
    regular = builder.build(history, "来聊聊", now=now)
    assert [item["content"] for item in regular if item["content"].startswith("（")] == [
        "（12 月 4 日 上午 10:00）", "（12 月 4 日 下午 14:00）", "（12 月 4 日 傍晚 17:00）",
    ]
    assert "已过了" not in regular[-2]["content"]
    exact = builder.build([history[-1]], "来聊聊", now=now + timedelta(minutes=1))
    assert "已过了" not in exact[-2]["content"]
    long_gap = builder.build(history, "来聊聊", now=now + timedelta(hours=1))
    assert "已过了约 3 小时" in long_gap[-2]["content"]


def test_time_macros_and_disabled_prompt_match_the_old_layout(tmp_path, card_document):
    macros = "{{date}} {{weekday}} {{time}} {{idle_duration}} {{unknown}}"
    card_document["data"].update(
        system_prompt=macros, mes_example=f"<START>\n{{{{char}}}}: 样例 {macros}",
        post_history_instructions=f"卡片 {macros} {{{{original}}}}",
    )
    path = tmp_path / "preset.json"
    path.write_text(json.dumps({"prompts": [
        {"identifier": "main", "content": f"预设 {macros}"},
        {"identifier": "jailbreak", "content": f"历史后 {macros}"},
    ]}), encoding="utf-8")
    book = Lorebook.from_dict({"entries": [{"key": ["{{time}}"], "content": f"世界书 {macros}"}]})
    card = Card(card_document)
    builder = PromptBuilder(card, "小舟", books=(book,), preset=Preset.load(path))
    now = datetime(2026, 12, 4, 9, 15, tzinfo=ZoneInfo("Asia/Shanghai"))
    history = [timestamped_turn(str(day), now - timedelta(days=day, minutes=1)) for day in (4, 3, 2)]
    current = "固定触发 {{time}}，下一条是我写的。"
    no_clock = builder.build(history, current)
    assert card.render("{{char}} " + macros, "小舟") == "小雨 " + macros
    assert f"世界书 {macros}" in [item["content"] for item in no_clock]
    built = builder.build(history, current, now=now, time_awareness=TimeAwarenessSettings(enabled=False))
    # The macro in the lore key matches rendered input independently of the macro in the book text.
    assert all(item["content"] != f"世界书 {macros}" for item in built)
    current = "固定触发 {{time}} 和 09:15，下一条是我写的。"
    no_clock = builder.build(history, current)
    built = builder.build(history, current, now=now, time_awareness=TimeAwarenessSettings(enabled=False))
    rendered = "2026-12-04 星期五 09:15 约 2 天 {{unknown}}"
    assert built == [
        item | {"content": item["content"].replace(macros, rendered)}
        for item in no_clock
    ]
    assert any("很久 {{unknown}}" in item["content"] for item in builder.build([], current, now=now))


def test_lorebook_order_depth_and_budget():
    embedded = Lorebook.from_dict({
        "scan_depth": 2,
        "token_budget": 10,
        "entries": [
            {"keys": ["花园"], "content": "花园的故事", "insertion_order": 11},
            {"keys": ["已经离开"], "content": "超出扫描深度", "insertion_order": 30},
            {"constant": True, "content": "常驻", "insertion_order": 4},
            {"constant": True, "content": "被总预算淘汰", "insertion_order": 1},
            {"constant": True, "enabled": False, "content": "禁用"},
            {"keys": ["旧屋"], "content": "预算淘汰词", "insertion_order": 5},
            {"keys": ["^灯塔[一二]号"], "use_regex": True, "enabled": True,
             "content": "塔内", "insertion_order": 15, "position": "after_char"},
        ],
    })
    standalone = Lorebook.from_dict({
        "entries": {
            "0": {"key": ["/小船\\d+/i"], "scanDepth": 4, "content": "小船", "order": 10,
                  "position": 4, "depth": 1, "role": 1},
            "1": {"key": ["塔内"], "content": "递归不会触发", "order": 100, "position": 1},
        }
    })
    builder = PromptBuilder(
        Card({"spec": "chara_card_v2", "data": {"name": "测试角色"}}),
        "小舟",
        books=(embedded, standalone),
        lore_budget=11,
    )
    old = {"role": "user", "content": "已经离开"}
    recent = {"role": "assistant", "content": "穿过后花园，见到旧屋和小船15"}
    messages = builder.build([(old, recent)], "灯塔二号到了")
    assert messages == [
        {"role": "system", "content": "常驻"},
        {"role": "system", "content": "花园的故事"},
        {"role": "system", "content": "塔内"},
        old,
        {"role": "user", "content": "小船"},
        recent,
        {"role": "user", "content": "灯塔二号到了"},
    ]


def test_lore_entry_depth_zero_and_book_specific_budget(card_document):
    book = Lorebook.from_dict({"token_budget": 3, "entries": [
        {"constant": True, "content": "预算之外", "insertion_order": 2},
        {"keys": ["花"], "content": "禁扫", "insertion_order": 3,
         "extensions": {"scan_depth": 0}},
        {"keys": ["海"], "content": "近海", "insertion_order": 4,
         "extensions": {"position": 4, "depth": 0, "role": 2}},
    ]})
    builder = PromptBuilder(Card(card_document), "小舟", books=(book,), lore_budget=150)
    messages = builder.build([], "海边有花")
    assert messages[-3:] == [
        {"role": "assistant", "content": "近海"},
        {"role": "system", "content": "继续当前场景。"},
        {"role": "user", "content": "海边有花"},
    ]
    assert all(m["content"] not in {"预算之外", "禁扫"} for m in messages)


def test_prompt_order_and_fixed_example_budget(card_document):
    card_document["data"]["character_book"] = {"entries": []}
    book = Lorebook.from_dict({"entries": [
        {"constant": True, "content": "角色后资料", "position": "after_char"},
        {"constant": True, "content": "记录内资料", "position": "at_depth", "depth": 1},
    ]})
    prompt = PromptBuilder(Card(card_document), "小舟", books=(book,), example_budget=9)
    history = [
        ({"role": "user", "content": str(i) * 1000}, {"role": "assistant", "content": "记录" * 500})
        for i in range(24)
    ]
    messages = prompt.build(history, "当前提问 {{char}}")
    assert messages[:7] == [
        {"role": "system", "content": "来自卡的系统提示。"},
        {"role": "system", "content": "小雨 和 小舟 是朋友。"},
        {"role": "system", "content": "性格从容。"},
        {"role": "system", "content": "两人在书房里。"},
        {"role": "system", "content": "角色后资料"},
        {"role": "user", "content": "早上好。"},
        {"role": "assistant", "content": "早，小舟。"},
    ]
    flat = [message for turn in history for message in turn]
    assert messages[7:] == [
        *flat[:-1], {"role": "system", "content": "记录内资料"}, flat[-1],
        {"role": "system", "content": "继续当前场景。"},
        {"role": "user", "content": "当前提问 {{char}}"},
    ]


def test_missing_post_history_does_not_add_text(card_document):
    del card_document["data"]["post_history_instructions"]
    builder = PromptBuilder(Card(card_document), "小舟")
    assert [m["content"] for m in builder.build([], "你好")] == [
        "来自卡的系统提示。", "小雨 和 小舟 是朋友。", "性格从容。", "两人在书房里。",
        "早上好。", "早，小舟。", "你好",
    ]


def test_preset_override_with_order_and_card_post_history(tmp_path, card_document):
    path = tmp_path / "preset.json"
    path.write_text(json.dumps({
        "temperature": 0.7,
        "openai_max_tokens": 500,
        "prompts": [
            {"identifier": "main", "role": "system", "content": "{{char}} 的预设系统提示。"},
            {"identifier": "jailbreak", "role": "system", "content": "历史后标记"},
            {"identifier": "active", "role": "user", "content": "预设补充"},
            {"identifier": "example", "role": "assistant", "content": "预设示范 {{user}}"},
            {"identifier": "disabled", "role": "system", "content": "未启用"},
        ],
        "prompt_order": [
            {"character_id": 100000, "order": []},
            {"character_id": 100001, "order": [
                {"identifier": "active", "enabled": True},
                {"identifier": "main", "enabled": True},
                {"identifier": "example", "enabled": True},
                {"identifier": "disabled", "enabled": False},
                {"identifier": "jailbreak", "enabled": True},
            ]},
        ],
    }), encoding="utf-8")
    preset = Preset.load(path)
    builder = PromptBuilder(Card(card_document), "小舟", preset=preset)
    assert preset.parameters == {"temperature": 0.7, "max_tokens": 500}
    messages = builder.build([], "你好")
    assert messages[:3] == [
        {"role": "user", "content": "预设补充"},
        {"role": "system", "content": "小雨 的预设系统提示。"},
        {"role": "assistant", "content": "预设示范 小舟"},
    ]
    assert [m["content"] for m in messages[3:]] == [
        "小雨 和 小舟 是朋友。", "性格从容。", "两人在书房里。", "早上好。", "早，小舟。",
        "继续当前场景。", "你好",
    ]


@pytest.mark.parametrize("card_text, preset_text, enabled, forbid, expected", [
    ("补充 {{original}}，{{user}}。", "{{char}} 延续场景", True, False, "补充 小雨 延续场景，小舟。"),
    ("", "{{char}} 延续场景", True, False, "小雨 延续场景"),
    ("{{original}}继续。", "", True, False, "继续。"),
    ("", "", True, False, ""),
    ("卡片指令", "预设指令", False, False, ""),
    ("卡片指令", "预设指令", True, True, "预设指令"),
])
def test_preset_post_history_slot(tmp_path, card_document, card_text, preset_text, enabled, forbid, expected):
    card_document["data"]["post_history_instructions"] = card_text
    path = tmp_path / "preset.json"
    path.write_text(json.dumps({
        "prompts": [{"identifier": "jailbreak", "role": "user", "content": preset_text,
                     "forbid_overrides": forbid}],
        "prompt_order": [{"character_id": 100001, "order": [
            {"identifier": "jailbreak", "enabled": enabled},
        ]}],
    }), encoding="utf-8")
    builder = PromptBuilder(Card(card_document), "小舟", preset=Preset.load(path))
    old = {"role": "user", "content": "上次提问"}
    reply = {"role": "assistant", "content": "上次回复"}
    messages = builder.build([(old, reply)], "这次提问")
    assert messages[6:] == [
        old, reply, *([{"role": "user", "content": expected}] if expected else []),
        {"role": "user", "content": "这次提问"},
    ]


def test_preset_post_history_can_be_positioned_in_chat(tmp_path, card_document):
    card_document["data"]["post_history_instructions"] = "卡片补充 {{original}}"
    path = tmp_path / "preset.json"
    path.write_text(json.dumps({"prompts": [
        {"identifier": "jailbreak", "role": "assistant", "injection_position": 1,
         "injection_depth": 0, "content": "预设原文"},
    ]}), encoding="utf-8")
    builder = PromptBuilder(Card(card_document), "小舟", preset=Preset.load(path))
    assert builder.build([], "这次提问")[6:] == [
        {"role": "user", "content": "这次提问"},
        {"role": "assistant", "content": "卡片补充 预设原文"},
    ]


def test_preset_in_chat_uses_history_insertion_with_world_book(tmp_path, card_document):
    path = tmp_path / "preset.json"
    path.write_text(json.dumps({"prompts": [
        {"identifier": "middle", "role": "assistant", "injection_position": 1,
         "injection_depth": 2, "content": "中间注入"},
        {"identifier": "tail", "role": "user", "injection_position": 1,
         "injection_depth": 0, "content": "结尾注入 {{user}}"},
        {"identifier": "default-depth", "injection_position": 1, "content": "默认深度"},
        {"identifier": "disabled", "injection_position": 1, "injection_depth": 0,
         "enabled": False, "content": "禁用注入"},
    ]}), encoding="utf-8")
    book = Lorebook.from_dict({"entries": [
        {"constant": True, "position": 4, "depth": 1, "role": 1, "content": "世界书"},
    ]})
    builder = PromptBuilder(Card(card_document), "小舟", books=(book,), preset=Preset.load(path))
    old = {"role": "user", "content": "上次提问"}
    reply = {"role": "assistant", "content": "上次回复"}
    assert builder.build([(old, reply)], "这次提问")[6:] == [
        {"role": "system", "content": "默认深度"}, old,
        {"role": "user", "content": "世界书"},
        {"role": "assistant", "content": "中间注入"}, reply,
        {"role": "system", "content": "继续当前场景。"},
        {"role": "user", "content": "这次提问"},
        {"role": "user", "content": "结尾注入 小舟"},
    ]


def test_build_loads_embedded_and_external_lore(settings, card_document):
    card_document["data"]["character_book"] = {
        "entries": [{"constant": True, "content": "内嵌资料", "insertion_order": 1}]
    }
    card = settings.data_dir / "card.json"
    card.write_text(json.dumps(card_document), encoding="utf-8")
    lorebook = settings.data_dir / "lorebook.json"
    lorebook.write_text(json.dumps({
        "entries": {"1": {"constant": True, "content": "独立资料", "order": 2, "position": 1}}
    }), encoding="utf-8")
    builder = load_prompt(replace(settings, card=card, lorebook=lorebook))
    assert [m["content"] for m in builder.build([], "你好")][4:6] == ["内嵌资料", "独立资料"]
