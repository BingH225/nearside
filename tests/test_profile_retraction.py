"""Check what an already-running second process will see after a private correction."""
from datetime import datetime

import pytest

from app.clone.conversation import SharedProfile
from app.core.messages import Message
from app.inner import commands, conversation
from app.inner.conversation import load_conversation
from app.memory.store import Memory, MergePlan
from app.reflection import profile
from app.reflection.profile import ProfileBuilder, retract_profile
from test_profile import Model, fact, insert, profile_model, setup


OLD = "雪橇编号"
DERIVED = "为蓝色雪橇选了六号"
KEEP = "喜欢折纸"


async def request(setup, monkeypatch, verb):
    settings, _, _ = setup
    now = int(datetime.fromisoformat("2026-12-01T16:00:00+08:00").timestamp())
    monkeypatch.setattr(commands, "time", lambda: now)
    monkeypatch.setattr(conversation, "time", lambda: now)
    model = Model(lambda *_: {"remove": [], "text": "雪橇编号改成七号", "type": "fact"})
    monkeypatch.setattr(conversation, "create_llm", lambda *args, **kwargs: model)
    chat = load_conversation(settings, fake=True)

    def incoming(text, key):
        return Message("inner", "qq", "private", settings.owner_id, key, text, now, False)

    argument = OLD + ("改成七号" if verb == "不对" else "")
    assert OLD in await chat.respond(incoming("/" + verb + " " + argument, "request"))
    return await chat.respond(incoming("确认", "confirm"))


@pytest.mark.parametrize(("verb", "state"), [("忘掉", "tombstone"), ("删除", "trash"), ("不对", "superseded")])
async def test_retract_indirect_fact_but_keep_independent_one(setup, monkeypatch, verb, state):
    settings, store, publish = setup
    old, other = insert(store, OLD), insert(store, KEEP)
    model = profile_model([fact(DERIVED, old, other), fact(KEEP, other)])
    assert await ProfileBuilder(settings, store, model).build()
    reader = SharedProfile(publish.parent, "小舟")
    assert DERIVED in reader() and KEEP in reader()
    result = await request(setup, monkeypatch, verb)
    assert store.get(old).state == state, result
    assert DERIVED not in reader()
    assert KEEP in reader()
    assert "七号" not in reader()
    assert len(model.calls) == 2


@pytest.mark.parametrize("last", ["kept", "forgotten", "corrected", "contradicted"])
async def test_merged_source_stands_while_its_replacement_does(setup, monkeypatch, last):
    settings, store, publish = setup
    unrelated, short, full, fullest = [insert(store, name) for name in (OLD, KEEP, "喜欢折纸船", "周末喜欢折纸船")]
    model = profile_model([fact(DERIVED, unrelated), fact(KEEP, short)])
    assert await ProfileBuilder(settings, store, model).build()
    # Two nights merge the published source while distillation fails, so the file keeps its old id.
    store.finish_reflection("2026-11-27", MergePlan(1800000000, 0, [(short, full, "new_contains_old")]))
    store.finish_reflection("2026-11-28", MergePlan(1800000000, 0, [(fullest, full, "old_contains_new")]))
    assert [store.get(key).state for key in (short, full, fullest)] == ["superseded", "superseded", "active"]
    if last == "forgotten":
        store.remove_memory(fullest, "tombstone", 1800000000, [])
    elif last == "corrected":
        assert store.correct_memory(fullest, Memory("不喜欢折纸", "fact", 1800000000), (1, 0), 1800000000)
    elif last == "contradicted":
        denial = insert(store, "已经不折纸了")
        store.finish_reflection("2026-11-29", MergePlan(1800000000, 0, [(fullest, denial, "conflict")]))
        conflict, = store.pending_conflicts(after=0)
        store.finish_reflection("2026-11-30", MergePlan(1800000000, 0, [], [(conflict.id, "confirmed_new")]))
    await request(setup, monkeypatch, "忘掉")
    assert DERIVED not in publish.read_text()
    assert (KEEP in publish.read_text()) == (last == "kept")


async def test_no_budget_refill_no_private_promotion_and_no_revive_on_restore(setup, monkeypatch):
    settings, store, publish = setup
    old, other = insert(store, OLD, importance=1), insert(store, KEEP, importance=.1)
    omitted = "从未展示" * 800
    visible = "曾经展示" * 800
    model = profile_model([
        fact(omitted, other), fact("只在内部", other, privacy="private"),
        fact(visible, old), fact("同一来源的另一结论", old),
    ])
    assert await ProfileBuilder(settings, store, model).build()
    reader = SharedProfile(publish.parent, "小舟")
    assert visible in reader() and omitted not in reader() and "只在内部" not in reader()
    assert "已移入回收站" in await request(setup, monkeypatch, "删除")
    assert publish.read_bytes() == b"" and reader() == ""
    assert store.restore_memory(old, 1800000000)
    retract_profile(settings, store)
    assert reader() == ""


async def test_retraction_survives_restart_failed_republish_and_more_deletions(setup, monkeypatch):
    settings, store, publish = setup
    one, two, three = [insert(store, name) for name in (OLD, KEEP, "羽毛球")]
    model = profile_model([fact(DERIVED, one), fact(KEEP, two), fact("周末打球", three)])
    assert await ProfileBuilder(settings, store, model).build()

    def fail(*args):
        raise OSError("模拟发布失败")

    with monkeypatch.context() as patch:
        patch.setattr(profile, "_atomic_publish", fail)
        with pytest.raises(OSError):
            await ProfileBuilder(settings, store, profile_model([fact("另一个版本", three)])).build()
    await request(setup, monkeypatch, "忘掉")
    assert DERIVED not in publish.read_text() and KEEP in publish.read_text()
    store.remove_memory(two, "trash", 1800000000, [])
    retract_profile(settings, store)
    assert publish.read_text() == "# 兴趣\n\n## 纸艺\n- 周末打球\n\n"


async def test_pre_index_publication_requires_exact_committed_copy(setup, monkeypatch):
    settings, store, publish = setup
    old, other = insert(store, OLD), insert(store, KEEP)
    model = profile_model([fact(DERIVED, old), fact(KEEP, other)])
    assert await ProfileBuilder(settings, store, model).build()
    with store.guard_profile() as db:
        db.execute("DELETE FROM profile_publication")
    await request(setup, monkeypatch, "忘掉")
    assert DERIVED not in publish.read_text() and KEEP in publish.read_text()


@pytest.mark.parametrize("cause", ["external_edit", "disk"])
async def test_unverified_or_unwritable_file_warns_owner_without_logging_contents(
    setup, monkeypatch, caplog, cause,
):
    settings, store, publish = setup
    old = insert(store, OLD)
    assert await ProfileBuilder(settings, store, profile_model([fact(DERIVED, old)])).build()

    def fail(*args):
        raise OSError(DERIVED)

    if cause == "external_edit":
        publish.write_text(DERIVED + " 外部文件")
    else:
        monkeypatch.setattr(profile, "_atomic_publish", fail)
    before = publish.read_bytes()
    response = await request(setup, monkeypatch, "忘掉")
    assert "已忘掉" in response and "分身共享画像可能仍有旧内容" in response
    assert store.get(old).state == "tombstone" and publish.read_bytes() == before
    assert DERIVED not in caplog.text


async def test_correction_during_commit_prevents_republishing_superseded_source(setup, monkeypatch):
    settings, store, publish = setup
    old = insert(store, OLD)
    model = profile_model([fact(DERIVED, old)])
    commit = profile.commit_reflection
    before = publish.read_bytes()

    def correct_after_commit(*args, **kwargs):
        result = commit(*args, **kwargs)
        assert store.correct_memory(old, Memory("新内容", "fact", 1800000000), (1, 0), 1800000000)
        return result

    monkeypatch.setattr(profile, "commit_reflection", correct_after_commit)
    with pytest.raises(ValueError, match="出处已失效"):
        await ProfileBuilder(settings, store, model).build()
    assert publish.read_bytes() == before


def test_remove_empty_sections_and_topics_without_reordering_kept_lines():
    old = "# 甲\n\n## 一\n- 1\n\n# 乙\n\n## 二\n- 2\n\n## 三\n- 3\n- 4\n\n## 四\n- 5\n\n"
    assert profile._without(old, [[1], [1, 2], [3], [1], [4]], {1}) == (
        "# 乙\n\n## 三\n- 3\n\n## 四\n- 5\n\n", [[3], [4]],
    )
