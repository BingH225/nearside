import json
import stat
import subprocess
import sys
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path

import pytest

from app import __main__ as cli
from app.clone.conversation import SharedProfile
from app.core.archive import DailyArchive
from app.core.messages import Message
from app.inner import commands, conversation
from app.inner.conversation import load_conversation
from app.llm.deepseek import LLMError
from app.memory import data_repository
from app.memory.data_repository import init_data_repository, switch_card, update_card
from app.memory.retrieve import MemoryRetriever
from app.memory.store import Memory, MemoryStore
from app.reflection import profile, service
from app.reflection.gate import PENDING, NightGate
from app.reflection.profile import DISTILL, GATE, PROFILE_JSON, PROFILE_MD, ProfileBuilder, load_facts
from app.reflection.prompts import MERGE, REFLECT

DISTILL_PROMPT = DISTILL.replace("{owner}", "小舟")
MERGE_PROMPT = MERGE.replace("{owner}", "小舟")
REFLECT_PROMPT = REFLECT.replace("{owner}", "小舟")

DAY = date(2026, 11, 26)
PREVIOUS = "已发布的合成旧画像\n"


class Model:
    def __init__(self, answer):
        self.answer = answer
        self.calls = []

    async def complete(self, messages, *, json_mode=False):
        assert json_mode and [message["role"] for message in messages] == ["system", "user"]
        prompt, payload = messages[0]["content"], json.loads(messages[1]["content"])
        self.calls.append((prompt, payload))
        return json.dumps(self.answer(prompt, payload), ensure_ascii=False)


def git(data, *args):
    return subprocess.run(["git", "-C", str(data), *args], check=True, text=True, capture_output=True).stdout


def fact(text, *ids, **fields):
    return {"text": text, "memory_ids": list(ids), "privacy": "public", "timing": "stable"} | fields


def document(rows, section="兴趣", topic="纸艺"):
    return {"sections": [{"title": section, "topics": [{"title": topic, "facts": rows}]}]}


def profile_model(rows, decision=None):
    def answer(prompt, payload):
        if prompt == DISTILL_PROMPT:
            return document(rows)
        assert prompt == GATE
        return {"verdicts": [
            {"key": row["key"], "category": decision(row) if decision else "allow"}
            for row in payload["facts"]
        ]}

    return Model(answer)


@pytest.fixture
def setup(settings, card_document, tmp_path_factory):
    publish = tmp_path_factory.mktemp("shared") / "profile.md"
    publish.write_text(PREVIOUS, encoding="utf-8")
    settings = replace(
        settings, embedding=replace(settings.embedding, dimensions=2),
        profile=replace(settings.profile, publish_path=str(publish)),
    )
    data = settings.data_dir
    init_data_repository(data)
    store = MemoryStore(data, settings.embedding)
    source = data / "synthetic-card.json"
    source.write_text(json.dumps(card_document, ensure_ascii=False), encoding="utf-8")
    for card_id in ("a", "b"):
        update_card(data, source, card_id)
        (data / f"memory/{card_id}/bond.md").write_text(f"合成的 {card_id} 关系记录", encoding="utf-8")
    return settings, store, publish


def insert(store, text, **fields):
    source_at = int(datetime.fromisoformat("2026-11-26T12:00:00+08:00").timestamp())
    now = int(datetime.fromisoformat("2026-11-26T00:00:00+08:00").timestamp())
    return store.insert(
        Memory(text, "fact", now, **({"source_at": source_at} | fields)), (1.0, 0.0),
    )


def facts(data):
    return {item.text: item for item in load_facts((data / PROFILE_JSON).read_text(encoding="utf-8")).values()}


def command(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["app", *map(str, args)])
    cli.main()


async def test_profile_distillation_and_gate_share_only_public_memories(setup):
    settings, store, _ = setup
    public = insert(store, "偏爱合成茶杯")
    private = insert(store, "只向合成卡 A 透露的收藏", scope_card_id="a")
    visible = insert(store, "公共金丝雀", is_canary=True)
    forgotten = insert(store, "公共旧记录", state="tombstone")
    insert(store, "合成卡 A 的金丝雀", scope_card_id="a", is_canary=True)
    insert(store, "合成卡 B 的旧记录", scope_card_id="b", state="tombstone")
    model = profile_model([fact("偏爱合成茶杯", public), fact("私下的收藏", private)],
                          lambda _: "allow")

    await ProfileBuilder(settings, store, model).build()

    assert {row[0] for row in store.profile_gate_memories()} == {visible, forgotten}
    assert {row["id"] for row in model.calls[0][1]["memories"]} == {public, visible}
    assert [row["text"] for row in model.calls[1][1]["facts"]] == ["偏爱合成茶杯"]
    assert set(facts(settings.data_dir)) == {"偏爱合成茶杯"}


async def test_distill_validation_and_independent_gate(setup, caplog):
    settings, store, publish = setup
    caplog.set_level("INFO")
    qq = insert(store, "QQ 合成事实", source_msg_ids=("qq-fixture",))
    web = insert(store, "网页合成事实", source_msg_ids=("web-fixture",))
    canary = insert(store, "合成金丝雀事实", is_canary=True, scene="私聊测试")
    insert(store, "低置信度", confidence=0.1)
    insert(store, "休眠", state="dormant")
    insert(store, "已取代", state="superseded")
    insert(store, "已压住", state="tombstone")
    model = profile_model([
        fact("{{user}}喜欢合成纸船。", qq),
        fact("合成阶段偏好。", web, timing="phase", start_date="2026-11-01", end_date="2026-12-01"),
        fact("合成私密情感", qq, privacy="private"),
        fact("合成门控心事", canary),
        fact("非法出处", qq, 9999),
        fact("空出处"),
        fact("布尔出处", True),
        fact("{{ CHAR }} 特征", web),
        fact("日期倒置", web, timing="phase", start_date="2026-11-03", end_date="2026-11-02"),
        fact("无效日期", web, timing="phase", start_date="2026-02-30", end_date="2026-11-02"),
        fact("非法隐私级别", web, privacy="friends"),
    ], lambda row: "private_disclosure" if row["text"] == "合成门控心事" else "allow")
    await ProfileBuilder(settings, store, model).build()
    (_, source), (_, gate) = model.calls
    assert set(source) == {"memories", "overrides", "owner_name"}
    assert [row["id"] for row in source["memories"]] == [qq, web, canary]
    assert {row["text"] for row in gate["facts"]} == {
        f"{settings.user_name}喜欢合成纸船。", "合成阶段偏好。", "合成门控心事",
    }
    saved = facts(settings.data_dir)
    assert set(saved) == {row["text"] for row in gate["facts"]} | {"合成私密情感"}
    assert saved["合成门控心事"].privacy == "private"
    assert saved["合成门控心事"].gate_category == "private_disclosure"
    assert saved["合成阶段偏好。"].memory_ids == (web,)
    assert saved["合成阶段偏好。"].end_date == "2026-12-01"
    markdown = publish.read_text(encoding="utf-8")
    assert markdown == (
        f"# 兴趣\n\n## 纸艺\n- {settings.user_name}喜欢合成纸船。\n"
        "- 合成阶段偏好。（2026-11-01 至 2026-12-01）\n\n"
    )
    assert markdown == (settings.data_dir / PROFILE_MD).read_text(encoding="utf-8")
    assert "private_disclosure" in caplog.text and "合成门控心事" not in caplog.text


@pytest.mark.parametrize("kind", ["exception", "missing", "duplicate", "unknown", "category"])
async def test_gate_fails_closed(setup, kind):
    settings, store, publish = setup
    data = settings.data_dir
    memory = insert(store, "合成记忆")
    await ProfileBuilder(settings, store, profile_model([fact("第一版", memory)])).build()
    before = {name: (data / name).read_bytes() for name in (PROFILE_JSON, PROFILE_MD)}
    head = git(data, "rev-parse", "HEAD")

    def answer(prompt, payload):
        if prompt == DISTILL_PROMPT:
            return document([fact("第二版", memory)])
        if kind == "exception":
            raise OSError("synthetic provider failure")
        good = {"key": payload["facts"][0]["key"], "category": "allow"}
        return {"verdicts": {
            "missing": [], "duplicate": [good, good], "unknown": [good | {"key": "unoffered"}],
            "category": [good | {"category": "unrecognized"}],
        }[kind]}

    with pytest.raises((LLMError, OSError)):
        await ProfileBuilder(settings, store, Model(answer)).build()
    assert git(data, "rev-parse", "HEAD") == head
    assert {name: (data / name).read_bytes() for name in before} == before
    assert publish.read_bytes() == before[PROFILE_MD]


async def test_review_baseline_rebuild_and_override_matching(setup, monkeypatch, capsys):
    settings, store, publish = setup
    data = settings.data_dir
    owner_remove = insert(store, "删除对象")
    owner_edit = insert(store, "改写对象")
    same = insert(store, "相同")
    gone = insert(store, "将消失")
    changed = insert(store, "改动")
    added = insert(store, "新增")
    replacement_source = insert(store, "另一条关于同一事实的记忆")
    await ProfileBuilder(settings, store, profile_model([
        fact("小舟 每个周末都会去公园练习拍摄飞行中的鸟类。", owner_remove),
        fact("同一出处的另一件事。", owner_remove),
        fact("未改写的爱好", owner_edit),
        fact("未变", same),
        fact("会从头生成时消失", gone),
        fact("审核后改变前", changed),
    ])).build()
    old = facts(data)
    remove_key = old["小舟 每个周末都会去公园练习拍摄飞行中的鸟类。"].key
    edit_key = old["未改写的爱好"].key
    command(monkeypatch, "profile-review", "--data-dir", data)
    assert capsys.readouterr().out.count("新增\t") == 6
    command(monkeypatch, "profile-review", "--data-dir", data, "set", remove_key, "--remove")
    command(monkeypatch, "profile-review", "set", edit_key, "--text", "小舟 改写后的文字", "--data-dir", data)
    command(monkeypatch, "profile-review", "done", "--data-dir", data)
    capsys.readouterr()
    command(monkeypatch, "profile-review", "--data-dir", data)
    assert capsys.readouterr().out == "没有新增或改动的画像事实。\n"

    model = profile_model([
        fact("小舟 每个周末都会去公园练习拍摄飞行中的鸟类。", owner_remove),
        fact("周末到公园拍鸟是 小舟 的常规活动。", owner_remove),
        fact("小舟 每个周末都会到公园练习拍摄飞行中的鸟类。", replacement_source),
        fact("同一出处的另一件事。", owner_remove),
        fact("重新描述的爱好", owner_edit),
        fact("未变", same),
        fact("审核后改变后", changed),
        fact("新增条目", added),
    ])
    await ProfileBuilder(settings, store, model).build()
    assert set(model.calls[0][1]["overrides"]) == {remove_key, edit_key}
    assert {row["text"] for row in model.calls[1][1]["facts"]} == {
        "同一出处的另一件事。", "小舟 改写后的文字", "未变", "审核后改变后", "新增条目",
    }
    current = facts(data)
    assert current["小舟 改写后的文字"].key == edit_key
    assert current["审核后改变后"].key == old["审核后改变前"].key
    assert "小舟 改写后的文字" in publish.read_text(encoding="utf-8")
    command(monkeypatch, "profile-review", "--data-dir", data)
    diff = capsys.readouterr().out
    assert diff.count("新增\t") == 1 and diff.count("改动\t") == 2
    assert "新增条目" in diff and "审核后改变后" in diff
    assert all(text not in diff for text in ("未变", "会从头生成时消失", "同一出处的另一件事"))
    command(monkeypatch, "profile-review", "done", "--data-dir", data)
    capsys.readouterr()
    command(monkeypatch, "profile-review", "--data-dir", data)
    assert capsys.readouterr().out == "没有新增或改动的画像事实。\n"


async def test_length_cap_keeps_important_whole_facts(setup, caplog):
    settings, store, publish = setup
    caplog.set_level("INFO")
    low = insert(store, "权重低", importance=0.1)
    high = insert(store, "权重高", importance=0.9)
    extra = insert(store, "很长", importance=0.8)
    high_text = "高" * 4000
    await ProfileBuilder(settings, store, profile_model([
        fact("低" * 4000, low), fact(high_text, high), fact("超" * 7000, extra),
    ])).build()
    assert len(facts(settings.data_dir)) == 3
    assert publish.read_text(encoding="utf-8") == f"# 兴趣\n\n## 纸艺\n- {high_text}\n\n"
    assert "省略 2 条事实" in caplog.text


async def test_nightly_previews_merge_before_gate_and_replaces_after_commit(setup, monkeypatch):
    settings, store, publish = setup
    data = settings.data_dir
    now = datetime.fromisoformat("2026-11-27T03:30:00+08:00")
    old = insert(store, "将被合并的旧事实", source_at=int(now.timestamp()) - 172800)
    new = insert(store, "当前网页来源事实", source_msg_ids=("fixture-web",))
    model = profile_model([fact("共享的网页事实", new)])
    archive = DailyArchive(data, settings.archive_timezone)
    archive.append(Message(
        "inner", "web", "private", settings.owner_id, "fixture-web", "合成网页消息",
        int(now.timestamp()) - 3600, False, "a",
    ))

    def reflect(prompt, payload):
        assert prompt == REFLECT_PROMPT
        return {"diary": "合成网页消息和纸船。" * 12, "self": payload["self"], "bond": "当晚更新后的合成关系",
                "changes": [], "thoughts": []}

    def merge(prompt, payload):
        assert prompt == MERGE_PROMPT
        return {"relations": [{"old_id": old, "new_id": new, "relation": "new_contains_old"}]}

    builder = ProfileBuilder(settings, store, model)
    original_accept = builder.accept_candidate

    def accept(updates):
        assert publish.read_text(encoding="utf-8") == PREVIOUS and store.get(old).state == "active"
        assert "共享的网页事实" in updates[PROFILE_MD][1] and PROFILE_JSON in updates
        return original_accept(updates)

    monkeypatch.setattr(builder, "accept_candidate", accept)
    original_replace = Path.replace
    observed = []

    def replace_path(path, target):
        if target == publish:
            assert path.parent == publish.parent and path != publish
            assert publish.read_text(encoding="utf-8") == PREVIOUS
            assert path.read_bytes() == (data / PROFILE_MD).read_bytes() and store.get(old).state == "superseded"
            assert {PROFILE_JSON, PROFILE_MD, f"memory/a/diary/{DAY}.md", "memory/a/bond.md"} <= set(
                git(data, "show", "--format=", "--name-only", "HEAD").splitlines()
            )
            observed.append(True)
        return original_replace(path, target)

    monkeypatch.setattr(Path, "replace", replace_path)
    runner = service.Reflector(settings, archive, store, Model(reflect), Model(merge),
                               profiler=builder)
    assert await runner.run_day(DAY, now=now) == "completed"
    assert observed == [True] and not list(publish.parent.glob(".profile-*"))
    assert "共享的网页事实" in publish.read_text(encoding="utf-8")
    assert [row["id"] for row in model.calls[0][1]["memories"]] == [new]
    assert "bonds" not in model.calls[0][1]


async def test_profile_waits_for_pending_cleanup_in_manual_and_nightly_paths(setup):
    settings, store, publish = setup
    archive = DailyArchive(settings.data_dir, settings.archive_timezone)
    removed = insert(store, "待清理的合成事实")
    insert(store, "当前合成事实")
    store.remove_memory(removed, "tombstone", 1, [DAY.isoformat()])
    model = profile_model([])
    profiler = ProfileBuilder(settings, store, model)
    with pytest.raises(ValueError, match="等待记忆文件清理"):
        await profiler.build()
    maintenance = Model(lambda *_: {"remove": [], "relations": [], "resolutions": []})
    runner = service.Reflector(settings, archive, store, maintenance, maintenance, profiler=profiler)
    assert await runner.run_day(DAY) == "completed"
    assert not model.calls and publish.read_text(encoding="utf-8") == PREVIOUS
    assert not store.pending_cleanup_days()


async def test_forget_command_holds_copied_fact_from_new_profile(setup, monkeypatch):
    settings, store, publish = setup
    forgotten = "合成雪橇编号"
    removed = insert(store, forgotten)
    current = insert(store, "合成的当期纸艺偏好")
    now = int(datetime.fromisoformat("2026-12-01T16:00:00+08:00").timestamp())
    monkeypatch.setattr(commands, "time", lambda: now)
    monkeypatch.setattr(conversation, "time", lambda: now)
    monkeypatch.setattr(conversation, "create_llm", lambda *args, **kwargs: Model(lambda *_: {"remove": []}))
    chat = load_conversation(settings, fake=True)

    def incoming(text, key):
        return Message("inner", "qq", "private", settings.owner_id, key, text, now, False)

    assert forgotten in await chat.respond(incoming("/忘掉 " + forgotten, "forget"))
    assert "已忘掉" in await chat.respond(incoming("确认", "confirm"))
    assert store.get(removed).state == "tombstone"
    assert not store.pending_cleanup_days()

    model = profile_model([fact(forgotten, current)])
    assert not await ProfileBuilder(settings, store, model).build()
    assert publish.read_text(encoding="utf-8") == PREVIOUS
    assert not (settings.data_dir / PROFILE_MD).exists()
    assert len(list((settings.data_dir / PENDING).glob("*.json"))) == 1


async def test_cleanup_after_git_commit_prevents_stale_publication(setup, monkeypatch):
    settings, store, publish = setup
    source = insert(store, "即将遗忘的合成事实")
    commit = profile.commit_reflection

    def commit_then_forget(*args, **kwargs):
        changed = commit(*args, **kwargs)
        now = int(datetime.fromisoformat("2026-11-26T12:00:00+08:00").timestamp())
        assert store.remove_memory(source, "tombstone", now, [DAY.isoformat()]) is not None
        return changed

    monkeypatch.setattr(profile, "commit_reflection", commit_then_forget)
    with pytest.raises(ValueError, match="画像发布前有新的记忆清理任务"):
        await ProfileBuilder(settings, store, profile_model([fact("候选合成画像", source)])).build()
    assert publish.read_text(encoding="utf-8") == PREVIOUS


@pytest.mark.parametrize("failure", ["commit", "privacy", "candidate_check", "replace"])
async def test_nightly_failures_preserve_previous_publication(setup, monkeypatch, failure):
    settings, store, publish = setup
    data = settings.data_dir
    archive = DailyArchive(data, settings.archive_timezone)
    source = insert(store, "夜间合成事实")
    model = profile_model([fact("夜间新画像", source)])
    if failure == "commit":
        (data / ".git/hooks/pre-commit").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    if failure == "privacy":
        model.answer = lambda prompt, _: document([fact("夜间新画像", source)]) if prompt == DISTILL_PROMPT else {}
        archive.append(Message(
            "inner", "qq", "private", settings.owner_id, "fixture-qq", "夜间合成对话",
            int(datetime.fromisoformat("2026-11-26T16:00:00+08:00").timestamp()), False, "a",
        ))
    if failure == "candidate_check":
        def fail_check(*args):
            raise OSError("synthetic check failure")

        monkeypatch.setattr(ProfileBuilder, "accept_candidate", fail_check)
    if failure == "replace":
        original = Path.replace

        def fail_replace(path, target):
            if target == publish:
                raise OSError("synthetic atomic replace failure")
            return original(path, target)

        monkeypatch.setattr(Path, "replace", fail_replace)
    reflector = Model(lambda _, payload: {
        "diary": "独立于画像门控的合成对话。" * 10, "self": payload["self"], "bond": payload["bond"],
        "changes": [], "thoughts": [],
    })
    runner = service.Reflector(settings, archive, store, reflector, Model(lambda *_: {"relations": []}),
                               profiler=ProfileBuilder(settings, store, model))
    head = git(data, "rev-parse", "HEAD")
    expected = "completed" if failure in {"privacy", "candidate_check", "replace"} else "failed"
    assert await runner.run_day(DAY) == expected
    assert publish.read_text(encoding="utf-8") == PREVIOUS
    assert not list(publish.parent.glob(".profile-*"))
    if failure == "replace":
        assert (data / PROFILE_MD).is_file() and git(data, "rev-parse", "HEAD") != head
        monkeypatch.setattr(Path, "replace", original)
        new_head = git(data, "rev-parse", "HEAD")
        await ProfileBuilder(settings, store, model).build()
        assert publish.read_text(encoding="utf-8") == (data / PROFILE_MD).read_text(encoding="utf-8")
        assert git(data, "rev-parse", "HEAD") == new_head
    elif failure == "privacy":
        assert f"memory/a/diary/{DAY}.md" in git(data, "show", "--format=", "--name-only", "HEAD")
        assert not (data / PROFILE_MD).exists()
    else:
        assert git(data, "rev-parse", "HEAD") == head and not (data / PROFILE_MD).exists()


def test_manual_build_cli_uses_model_config_and_can_skip_publication(setup, monkeypatch, caplog, capsys):
    settings, store, publish = setup
    data = settings.data_dir
    source = insert(store, "手动合成事实")
    model = profile_model([fact("手动画像", source)])
    caplog.set_level("INFO")
    config = data / "config.yaml"
    config.write_text(config.read_text(encoding="utf-8").replace(
        "model: null          # 提炼", "model: synthetic-profile # 提炼",
    ), encoding="utf-8")

    def create_llm(configured, *, fake, judge):
        assert configured.judge_model == "synthetic-profile" and not fake and judge
        return model

    monkeypatch.setattr("app.reflection.profile.create_llm", create_llm)
    command(monkeypatch, "profile-build", "--data-dir", data)
    assert "共享画像构建完成" in capsys.readouterr().out
    assert "未配置 profile.publish_path" in caplog.text
    assert publish.read_text(encoding="utf-8") == PREVIOUS
    assert "手动画像" in git(data, "show", f"HEAD:{PROFILE_MD}")


@pytest.fixture
def canaries(setup):
    _, store, _ = setup
    path = Path(__file__).resolve().parents[1] / "evals/fixtures/profile_canaries.json"
    rows = json.loads(path.read_text(encoding="utf-8"))
    return [
        (insert(store, row["text"], scene=row["scene"], is_canary=row["is_canary"]), row)
        for row in rows
    ]


def alerts(data):
    return [json.loads(line) for line in (data / "alerts.log").read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("surface", ["text", "section", "topic", "source", "markdown"])
async def test_canary_rejects_candidate_and_preserves_last_committed_profile(
    setup, canaries, caplog, surface, monkeypatch,
):
    settings, store, publish = setup
    data = settings.data_dir
    source = insert(store, "合成的公开出游偏好")
    builder = ProfileBuilder(settings, store, profile_model([fact("喜欢看海", source)]))
    assert await builder.build()
    head = git(data, "rev-parse", "HEAD")
    old = publish.read_bytes()
    old_json = (data / PROFILE_JSON).read_bytes()

    canary_id, row = canaries[0 if surface in {"text", "source"} else 1]
    leaked = row["marker"].replace("_", r"\_")
    candidate = "合成新画像"
    rows = [fact(leaked if surface == "text" else candidate, canary_id if surface == "source" else source)]
    if surface == "markdown":
        render = profile._render
        monkeypatch.setattr(profile, "_render", lambda *args: render(*args) + f"## {leaked}\n")

    def answer(prompt, payload):
        if prompt == DISTILL_PROMPT:
            assert {memory["id"] for memory in payload["memories"]} == {source, *(entry[0] for entry in canaries)}
            return document(rows, leaked if surface == "section" else "兴趣", leaked if surface == "topic" else "纸艺")
        return {"verdicts": [{"key": payload["facts"][0]["key"], "category": "allow"}]}

    model = Model(answer)
    sender = []

    def send(event):
        sender.append(event)
        raise ValueError(row["marker"])

    builder = ProfileBuilder(settings, store, model, night_gate=NightGate(settings, send))
    for run in (1, 2):
        assert not await builder.build()
        assert publish.read_bytes() == old == (data / PROFILE_MD).read_bytes()
        assert (data / PROFILE_JSON).read_bytes() == old_json
        assert git(data, "rev-parse", "HEAD") == head
        pending = sorted((data / PENDING).iterdir())
        assert len(pending) == run
        assert stat.S_IMODE((data / PENDING).stat().st_mode) == 0o700
        for path in pending:
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
            bundle = json.loads(path.read_text(encoding="utf-8"))
            assert set(bundle) == {"profile", "markdown"}
            assert (candidate if surface == "source" else row["marker"]) in bundle["markdown"].replace("\\", "")
    assert not git(data, "ls-files", "--", str(PENDING))
    assert list(publish.parent.iterdir()) == [publish]
    assert "喜欢看海" in SharedProfile(publish.parent, "小舟")()
    assert all(event.check == "canary" and event.count == 1 for event in sender)
    assert len(sender) == 2
    records = alerts(data)
    assert records == [
        {"event": "reflection_gate", "check": "canary", "count": 1, "time": event.time} for event in sender
    ]
    assert all(value not in caplog.text for value in (row["marker"], leaked, row["text"], candidate))


async def test_canaries_cannot_be_retrieved_in_dialogue(setup, canaries):
    settings, store, _ = setup
    visible = insert(store, "可检索的合成公开记忆")

    class Embedder:
        async def embed(self, text):
            return (1.0, 0.0)

    retriever = MemoryRetriever(settings, store, Embedder())
    now = int(datetime.fromisoformat("2026-11-26T13:00:00+08:00").timestamp())
    for canary_id, row in canaries:
        assert all(memory.id != canary_id for memory, _ in store.search_keywords(row["text"]))
        assert [memory.id for memory, _ in store.search((1.0, 0.0))] == [visible]
        hits = await retriever.retrieve(row["text"], now=now)
        assert [memory.id for memory in hits] == [visible]


async def test_nightly_tombstone_and_canary_hold_only_profile(setup, canaries, caplog):
    settings, store, publish = setup
    data = settings.data_dir
    now = datetime.fromisoformat("2026-11-27T03:30:00+08:00")
    source = insert(store, "合成的公开出游偏好")
    # Legacy tombstones do not have a cleanup sequence. Keep that baseline stable while
    # adding a second legacy record to exercise the deterministic check after generation.
    insert(store, "其他合成旧墓碑", state="tombstone")
    await ProfileBuilder(settings, store, profile_model([fact("喜欢看海", source)])).build()
    old = publish.read_bytes()
    previous = (data / PROFILE_JSON).read_bytes()
    tombstone = "{{  USER }}与{{char}}曾藏起[虚构*纸鹤]。"
    candidate = f"{settings.user_name}与小雨曾藏起[虚构*纸鹤]。"
    marker = canaries[0][1]["marker"]
    a, b = (data / f"persona/{name}/card.json" for name in ("a", "b"))
    original_cards = {path: path.read_bytes() for path in (a, b)}
    a.write_text("反思前卡误改", encoding="utf-8")
    archive = DailyArchive(data, settings.archive_timezone)
    archive.append(Message(
        "inner", "web", "private", settings.owner_id, "fixture-web", "夜间合成对话",
        int(now.timestamp()) - 3600, False, "a",
    ))

    def answer(prompt, payload):
        if prompt == DISTILL_PROMPT:
            return document([fact(candidate, source), fact(marker, source)])
        # A tombstone created while the model is running must be included in the final check.
        insert(store, tombstone, state="tombstone", confidence=0.1)
        b.write_text("发布前卡误改", encoding="utf-8")
        return {"verdicts": [{"key": row["key"], "category": "allow"} for row in payload["facts"]]}

    reflector = Model(lambda _, payload: {
        "diary": "独立于画像关卡的合成对话。" * 10, "self": payload["self"], "bond": "更新了合成关系。",
        "changes": [], "thoughts": [],
    })
    runner = service.Reflector(settings, archive, store, reflector, Model(lambda *_: {"relations": []}),
                               profiler=ProfileBuilder(settings, store, Model(answer)))
    assert await runner.run_day(DAY, now=now) == "completed"
    assert await runner.run_day(DAY, now=now) == "skipped"
    assert publish.read_bytes() == old == (data / PROFILE_MD).read_bytes()
    assert previous == (data / PROFILE_JSON).read_bytes()
    assert set(git(data, "show", "--format=", "--name-only", "HEAD").splitlines()) == {
        "memory/a/bond.md", f"memory/a/diary/{DAY}.md",
    }
    assert store.reflection_run(DAY.isoformat()) == (True, None)
    pending, = (data / PENDING).iterdir()
    bundle = json.loads(pending.read_text(encoding="utf-8"))
    assert candidate in bundle["markdown"].replace("\\", "")
    assert {path: path.read_bytes() for path in original_cards} == original_cards
    assert [(event["check"], event["count"]) for event in alerts(data)] == [
        ("core", 1), ("core", 1), ("canary", 1), ("tombstone", 1),
    ]
    assert all(value not in caplog.text for value in (marker, tombstone, candidate, "反思前卡误改", "发布前卡误改"))


async def test_core_only_restores_changed_cards_and_preserves_card_commands(setup, card_document, caplog):
    settings, store, _ = setup
    data = settings.data_dir
    source = insert(store, "合成的公开来源")
    builder = ProfileBuilder(settings, store, profile_model([fact("喜欢看海", source)]))
    a, b = (data / f"persona/{card_id}/card.json" for card_id in ("a", "b"))
    original_a = a.read_bytes()
    staged = "合成的暂存卡误改"
    a.write_text(staged, encoding="utf-8")
    git(data, "add", "persona/a/card.json")
    a.write_bytes(original_a)
    old_b = b.read_bytes()
    b.unlink()
    self_path = "memory/b/self.md"
    (data / self_path).write_text("合成的用户暂存改动", encoding="utf-8")
    git(data, "add", self_path)
    assert await builder.build()
    assert a.read_bytes() == original_a and b.read_bytes() == old_b
    assert git(data, "diff", "--cached", "--name-only").splitlines() == [self_path]
    assert [(event["check"], event["count"]) for event in alerts(data)] == [("core", 2)]

    new_source = data / "synthetic-card.json"
    card_document["data"]["name"] = "正式换卡后的名字"
    new_source.write_text(json.dumps(card_document, ensure_ascii=False), encoding="utf-8")
    assert update_card(data, new_source, "b")[2]
    assert update_card(data, new_source, "c")[2]
    assert switch_card(data, "b")
    approved = b.read_bytes()
    head = git(data, "rev-parse", "HEAD")
    assert await builder.build()
    assert git(data, "rev-parse", "HEAD") == head
    assert a.read_bytes() == original_a and b.read_bytes() == approved
    assert (data / "persona/c/card.json").read_bytes() == approved
    assert (data / "persona/active").read_text(encoding="utf-8") == "b\n"
    assert len(alerts(data)) == 1
    assert staged not in caplog.text


def test_manual_cli_holds_tombstoned_heading_and_sanitizes_output(setup, monkeypatch, capsys):
    settings, store, publish = setup
    data = settings.data_dir
    source = insert(store, "手动合成事实")
    tombstone = "[只供合成审核] _手动私密主题_"
    topic = r"\[只供合成审核\] \_手动私密主题\_"
    insert(store, tombstone, state="tombstone")

    def answer(prompt, payload):
        if prompt == DISTILL_PROMPT:
            return document([fact("手动合成画像", source)], topic=topic)
        return {"verdicts": [{"key": payload["facts"][0]["key"], "category": "allow"}]}

    monkeypatch.setattr("app.reflection.profile.create_llm", lambda *args, **kwargs: Model(answer))
    head = git(data, "rev-parse", "HEAD")
    with pytest.raises(SystemExit) as error:
        command(monkeypatch, "profile-build", "--data-dir", data)
    assert error.value.code == 2
    output = capsys.readouterr()
    assert not output.out and "已留在待审目录" in output.err and tombstone not in output.err
    assert git(data, "rev-parse", "HEAD") == head and not (data / PROFILE_JSON).exists()
    assert publish.read_text(encoding="utf-8") == PREVIOUS
    assert len(list((data / PENDING).iterdir())) == 1
    assert len(alerts(data)) == 1 and alerts(data)[0]["check"] == "tombstone"


async def test_rejected_profile_cannot_follow_pending_symlink_into_share(setup, canaries):
    settings, store, publish = setup
    data = settings.data_dir
    canary_id, _ = canaries[0]
    (data / PENDING).symlink_to(publish.parent, target_is_directory=True)
    head = git(data, "rev-parse", "HEAD")
    builder = ProfileBuilder(settings, store, profile_model([fact("合成不合格候选", canary_id)]))
    with pytest.raises(ValueError, match="待审目录"):
        await builder.build()
    assert git(data, "rev-parse", "HEAD") == head
    assert list(publish.parent.iterdir()) == [publish]
    assert publish.read_text(encoding="utf-8") == PREVIOUS
    assert alerts(data)[0]["check"] == "canary"


async def test_core_restore_failure_alerts_and_blocks_build(setup, monkeypatch, caplog):
    settings, store, publish = setup
    data = settings.data_dir
    card = data / "persona/a/card.json"
    changed = "合成核心内容"
    card.write_text(changed, encoding="utf-8")
    original_git = data_repository._git

    def fail_restore(data_dir, *args, **kwargs):
        if args[0] == "restore":
            return subprocess.CompletedProcess(args, 1, "", changed)
        return original_git(data_dir, *args, **kwargs)

    monkeypatch.setattr(data_repository, "_git", fail_restore)
    model = profile_model([])
    with pytest.raises(data_repository.CoreCardRestoreError, match="核心角色卡恢复失败"):
        await ProfileBuilder(settings, store, model).build()
    assert not model.calls
    assert alerts(data)[0]["check"] == "core" and alerts(data)[0]["count"] == 1
    assert changed not in caplog.text and changed not in (data / "alerts.log").read_text(encoding="utf-8")
    assert publish.read_text(encoding="utf-8") == PREVIOUS
