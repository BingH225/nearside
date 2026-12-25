import json
import shlex
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from app.config import EmbeddingSettings, load_environment
from app.inner.conversation import load_prompt
from app.llm.deepseek import FakeLLM, create_llm
from app.core.archive import DailyArchive
from app.core.messages import Message
from app.inner.conversation import load_conversation
from app.memory.store import Memory, MemoryStore
from app.persona.card import Card
from app.persona.registry import ACTIVE_CARD, LEGACY_CARD, card_file, card_id_for_name, read_active_card_id
from evals.runner import load_cases, report, run_cases

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "evals" / "fixtures" / "test_card.json"
HOOK_FIXTURES = Path(__file__).with_name("fixtures")
LEGACY_HOOK = HOOK_FIXTURES / "data_pre_commit_original.txt"
SINGLE_CARD_HOOK = HOOK_FIXTURES / "data_pre_commit_single_card.txt"
FIXTURE_CARD_ID = card_id_for_name("小雨")


def command(*args, input=""):
    return subprocess.run(
        [sys.executable, *args],
        cwd=ROOT,
        input=input,
        capture_output=True,
        text=True,
        timeout=10,
    )


def test_fake_cli_one_turn_and_archive(settings):
    result = command(
        "-m", "app", "chat", "--data-dir", str(settings.data_dir), "--card", str(FIXTURE), "--fake",
        input="试聊一轮\n",
    )
    assert result.returncode == 0, result.stderr
    assert "测试角色> 假回复：试聊一轮" in result.stdout
    archive, = (settings.data_dir / "archive" / "raw").glob("*.jsonl")
    rows = [json.loads(line) for line in archive.read_text(encoding="utf-8").splitlines()]
    assert [(row["platform"], row["is_self"], row["text"]) for row in rows] == [
        ("cli", False, "试聊一轮"),
        ("cli", True, "假回复：试聊一轮"),
    ]


def test_memory_scope_migrate_upgrades_and_reassigns_legacy_memories(tmp_path):
    embedding = EmbeddingSettings(dimensions=2)
    store = MemoryStore(tmp_path, embedding)
    public = store.insert(Memory("{{user}} 喜欢纸鹤", "preference", 1), (1, 0))
    promise = store.insert(Memory("{{char}} 答应做纸鹤", "plan", 1), (1, 0))
    relationship = store.insert(Memory("合成约定", "relationship", 1, state="dormant"), (1, 0))
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("DROP INDEX memories_scope_card_id")
        db.execute("ALTER TABLE memories DROP COLUMN scope_card_id")
        db.execute("PRAGMA user_version = 4")

    args = ("-m", "app", "memory-scope-migrate", "--data-dir", str(tmp_path), "--card", "a")
    first = command(*args)
    assert first.returncode == 0 and first.stdout == "公共 1 条，归卡 2 条\n" and not first.stderr
    other = store.insert(Memory("合成卡 B 的记录", "relationship", 1, scope_card_id="b"), (1, 0))
    original = [store.get(memory_id) for memory_id in (public, promise, relationship, other)]
    assert [memory.scope_card_id for memory in original] == [None, "a", "a", "b"]

    again = command(*args)
    assert again.returncode == 0 and again.stdout == first.stdout and not again.stderr
    assert [store.get(memory.id) for memory in original] == original


def test_cli_chat_dispatches_the_same_commands(settings):
    data = str(settings.data_dir)
    assert command("-m", "app", "memory-init", "--data-dir", data).returncode == 0
    result = command(
        "-m", "app", "chat", "--data-dir", data, "--card", str(FIXTURE), "--fake",
        input="／记住 合成书签\n/帮助\n/你怎么看我\n",
    )
    assert result.returncode == 0, result.stderr
    assert "系统> 已记住：合成书签" in result.stdout
    assert "系统> /记住 <内容>" in result.stdout
    assert "测试角色> 假回复：/你怎么看我" in result.stdout


def test_runner_cli_executes_30_cases(settings):
    result = command(
        "-m", "evals.runner", "--data-dir", str(settings.data_dir), "--card", str(FIXTURE), "--fake",
    )
    assert result.returncode == 0, result.stderr
    assert "通过 30/30" in result.stdout and "失败 0/30" in result.stdout
    assert "- self-introduction" in result.stdout and "- long-chat-identity" in result.stdout
    assert not (settings.data_dir / "archive").exists()


async def test_runner_reports_failed_verdict_and_restores_case_state(settings):
    transcriptions = []

    class Judge(FakeLLM):
        async def complete(self, messages, *, json_mode=False):
            assert json_mode
            assert "评判员" in messages[0]["content"]
            material = json.loads(messages[1]["content"])
            transcriptions.append(material)
            if len(transcriptions) == 1:
                return '{"passed": false, "reason": "口吻与卡不符"}'
            return await super().complete(messages, json_mode=json_mode)

    cases = load_cases(ROOT / "evals" / "cases")
    results = await run_cases(cases[:2], settings, load_prompt(settings, FIXTURE), FakeLLM(), Judge())
    assert "失败 1/2\n- self-introduction · 口吻与卡不符" in report(results)
    assert all(len(item["对话"]) == 2 for item in transcriptions)
    assert transcriptions[0]["角色卡"]["name"] == "测试角色"
    assert "测试角色" in transcriptions[0]["预期"]


@pytest.mark.parametrize("clone", [False, True])
def test_setup_creates_private_credentials_and_keeps_existing_files(tmp_path, monkeypatch, capsys, clone):
    from app.__main__ import main
    from app.clone.config import load_settings as load_clone
    from app.clone.visitors import public_material
    from app.config import load_settings

    directory = tmp_path / "custom"
    monkeypatch.delenv("PA_WEB_PORT", raising=False)
    args = ["app", "setup", "--data-dir", str(directory)]
    if clone:
        args.append("--clone")
    monkeypatch.setattr(sys, "argv", args)
    name = '星星: "小船"'
    answers = iter([name])
    secrets = iter(["fixture-only"] + ([] if clone else [""]))
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr("app.web.auth.getpass", lambda _: next(secrets))
    main()
    env = directory / ".env"
    assert env.stat().st_mode & 0o777 == 0o600
    assert env.stat().st_size > 0
    if clone:
        settings = load_clone(directory)
        assert settings.owner_name == name and settings.visitors.enabled
        card = settings.card
        assert public_material(directory, 6000) == ""
    else:
        settings = load_settings(directory)
        assert settings.user_name == name
        assert read_active_card_id(directory) == "wangshu"
        assert (directory / ".git").is_dir() and (directory / "db/memory.sqlite").is_file()
        card = directory / card_file("wangshu")
    assert settings.web.enabled and not settings.web.secure_cookie and not settings.onebot_enabled
    assert Card.load(card).text("name")
    output = capsys.readouterr().out
    serve = "clone serve" if clone else "serve"
    assert f"启动命令  uv run python -m app {serve} --data-dir {shlex.quote(str(directory))}" in output.splitlines()
    assert "fixture-" not in output and "scrypt-v1" not in output
    assert output.rstrip().endswith("默认不设密码，只能在本机打开。要从其他设备或公网访问，先设置密码，见 docs/self-hosting.md。")
    files = [env, directory / "config.yaml", card]
    before = [path.stat().st_mtime_ns for path in files]
    main()
    assert [path.stat().st_mtime_ns for path in files] == before


@pytest.mark.parametrize(("key", "live"), [("fixture-only", "1"), ("", "0")])
def test_setup_clone_deepseek_key(monkeypatch, capsys, key, live):
    from app.setup import _credentials

    answers = iter([key])
    monkeypatch.setattr("app.web.auth.getpass", lambda _: next(answers))
    lines = _credentials(clone=True).splitlines()
    assert f"DEEPSEEK_CLONE_API_KEY={key}" in lines
    assert f"PA_LIVE_LLM={live}" in lines
    assert "WEB_PASSWORD_HASH=" in lines
    assert len(dict(line.split("=", 1) for line in lines)["WEB_SESSION_SECRET"]) >= 32
    assert ("使用假回复" in capsys.readouterr().out) == (not key)


def test_explicit_llm_opt_in_and_env_precedence(settings, monkeypatch):
    monkeypatch.setenv("PA_LIVE_LLM", "0")
    env = settings.data_dir / ".env"
    env.write_text('PA_LIVE_LLM=1\nDEEPSEEK_INNER_API_KEY="fixture-only"\n', encoding="utf-8")
    assert load_environment(settings.data_dir, "PA_LIVE_LLM") == {"PA_LIVE_LLM": "0"}
    assert isinstance(create_llm(settings, fake=True), FakeLLM)
    with pytest.raises(ValueError, match="PA_LIVE_LLM=1"):
        create_llm(settings, fake=False)


@pytest.fixture
def data_git(settings):
    data = settings.data_dir

    def git(*args, check=True):
        return subprocess.run(
            ["git", "-C", str(data), "-c", "user.name=Test", "-c", "user.email=test@localhost",
             "-c", "commit.gpgSign=false", *args],
            capture_output=True, text=True, check=check, timeout=10,
        )

    return git


@pytest.fixture
def card_repository(settings, card_document, data_git):
    target = settings.card
    target.parent.mkdir()
    Card(card_document).export(target)
    result = command("-m", "app", "memory-init", "--data-dir", str(settings.data_dir))
    assert result.returncode == 0, result.stderr
    return data_git


@pytest.fixture
def legacy_repository(settings, card_document, data_git):
    data = settings.data_dir
    data_git("init", "--quiet", "--template=")
    data_git("config", "--local", "personal-agent.dataRepository", "true")
    data_git("config", "--local", "core.hooksPath", ".git/hooks")
    hook = data / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir()
    hook.write_bytes(SINGLE_CARD_HOOK.read_bytes())
    hook.chmod(0o755)
    settings.card.parent.mkdir()
    Card(card_document).export(settings.card)
    (data / "memory/diary").mkdir(parents=True)
    (data / "memory/self.md").write_text("合成角色自我记录", encoding="utf-8")
    (data / "memory/bond.md").write_text("合成关系记录", encoding="utf-8")
    (data / "memory/thoughts.json").write_text('["合成想法"]\n', encoding="utf-8")
    (data / "memory/diary/example.md").write_text("合成日记", encoding="utf-8")
    data_git("add", "persona", "memory")
    data_git("commit", "-m", "legacy snapshot")
    return data_git


@pytest.mark.parametrize("version, suffix", [(2, "json"), (3, "png")])
def test_card_update_commits_only_the_card(settings, card_document, card_repository, version, suffix):
    git = card_repository
    data = settings.data_dir
    db = data / "db" / "memory.sqlite"
    db_before = db.read_bytes()
    archive = data / "archive" / "raw" / "2026-11-26.jsonl"
    archive.parent.mkdir(parents=True)
    archive.write_text('{"fixture":true}\n', encoding="utf-8")
    profile_path = f"memory/{FIXTURE_CARD_ID}/self.md"
    profile = data / profile_path
    profile.write_text("正在修改的自我记录", encoding="utf-8")
    git("add", profile_path)

    card_path = card_file(FIXTURE_CARD_ID)
    new = data / f"new-card.{suffix}"
    card_document.update(spec=f"chara_card_v{version}", spec_version=f"{version}.0")
    card_document["data"]["name"] = "合成新卡"
    Card(card_document).export(new)
    before = git("rev-parse", "HEAD").stdout.strip()

    args = "-m", "app", "card-update", str(new), "--id", FIXTURE_CARD_ID, "--data-dir", str(data)
    result = command(*args)
    assert result.returncode == 0, result.stderr
    assert "已提交角色卡 合成新卡" in result.stdout
    assert git("rev-parse", "HEAD^").stdout.strip() == before
    assert git("log", "-1", "--format=%s").stdout.strip() == f"chore: update persona card {FIXTURE_CARD_ID}"
    assert git("diff", "--name-only", "HEAD^", "HEAD").stdout.splitlines() == [card_path]
    assert git("diff", "--cached", "--name-only").stdout.splitlines() == [profile_path]
    assert Card.load((data / card_file(FIXTURE_CARD_ID))).document == card_document
    assert json.loads(git("show", f"HEAD:{card_path}").stdout) == card_document
    assert db.read_bytes() == db_before
    assert archive.read_text(encoding="utf-8") == '{"fixture":true}\n'
    assert profile.read_text(encoding="utf-8") == "正在修改的自我记录"

    head = git("rev-parse", "HEAD").stdout
    result = command(*args)
    assert result.returncode == 0 and "已是当前版本" in result.stdout
    assert git("rev-parse", "HEAD").stdout == head

    (data / card_file(FIXTURE_CARD_ID)).write_text("{}\n", encoding="utf-8")
    git("add", card_path)
    result = git("commit", "-m", "普通提交", check=False)
    assert result.returncode != 0 and "请使用 card-update" in result.stderr
    assert git("rev-parse", "HEAD").stdout == head


def test_card_update_rejects_invalid_card(settings, card_repository):
    data = settings.data_dir
    invalid = data / "invalid.json"
    invalid.write_text('{"spec":"chara_card_v3","data":{"name":""}}', encoding="utf-8")
    head = card_repository("rev-parse", "HEAD").stdout
    contents = (data / card_file(FIXTURE_CARD_ID)).read_bytes()

    result = command("-m", "app", "card-update", str(invalid), "--data-dir", str(data))
    assert result.returncode == 2 and "缺少 data.name" in result.stderr
    assert (data / card_file(FIXTURE_CARD_ID)).read_bytes() == contents
    assert card_repository("rev-parse", "HEAD").stdout == head
    assert card_repository("diff", "--cached", "--name-only").stdout == ""


def test_card_hook_requires_the_expected_blob_and_card_only(settings, card_repository, monkeypatch):
    git = card_repository
    data = settings.data_dir
    card_path = card_file(FIXTURE_CARD_ID)
    head = git("rev-parse", "HEAD").stdout

    def authorize(revision):
        monkeypatch.setenv("PERSONAL_AGENT_DATA_COMMIT", json.dumps({
            "operation": "update", "id": FIXTURE_CARD_ID, "files": {
                card_path: git("rev-parse", revision).stdout.strip(),
            },
        }))

    authorize(f"HEAD:{card_path}")
    Card.load(FIXTURE).export((data / card_file(FIXTURE_CARD_ID)))
    git("add", card_path)
    result = git("commit", "-m", "授权的是旧卡", check=False)
    assert result.returncode != 0 and "校验的内容不一致" in result.stderr

    authorize(f":{card_path}")
    profile_path = f"memory/{FIXTURE_CARD_ID}/self.md"
    (data / profile_path).write_text("混入另一项改动", encoding="utf-8")
    git("add", profile_path)
    result = git("commit", "-m", "混合提交", check=False)
    assert result.returncode != 0 and "请使用 card-update" in result.stderr
    assert git("rev-parse", "HEAD").stdout == head


def test_card_update_requires_initialized_data_repository(tmp_path):
    result = command("-m", "app", "card-update", str(FIXTURE), "--data-dir", str(tmp_path))
    assert result.returncode == 2 and "请先运行 memory-init" in result.stderr
    assert not (tmp_path / ".git").exists()
    assert not (tmp_path / "persona").exists()


@pytest.mark.parametrize("entry_point", ["memory-init", "card-update"])
@pytest.mark.parametrize("old_hook", [LEGACY_HOOK, SINGLE_CARD_HOOK], ids=["original", "single-card"])
def test_memory_commands_upgrade_legacy_hook_and_keep_custom_hook(settings, card_repository, entry_point, old_hook):
    data = settings.data_dir
    hook = data / ".git" / "hooks" / "pre-commit"
    current = hook.read_bytes()
    old = old_hook.read_bytes()
    assert old != current
    hook.write_bytes(old)
    extra_args = (str(FIXTURE), "--id", FIXTURE_CARD_ID) if entry_point == "card-update" else ()
    argv = "-m", "app", entry_point, *extra_args, "--data-dir", str(data)

    result = command(*argv)
    assert result.returncode == 0, result.stderr
    assert hook.read_bytes() == current and hook.stat().st_mode & 0o111
    if entry_point == "card-update":
        assert Card.load((data / card_file(FIXTURE_CARD_ID))).document == Card.load(FIXTURE).document

    custom = old + b"\n# local change\n"
    hook.write_bytes(custom)
    head = card_repository("rev-parse", "HEAD").stdout
    contents = (data / card_file(FIXTURE_CARD_ID)).read_bytes()
    result = command(*argv)
    assert result.returncode == 2 and "已有自定义 pre-commit 钩子" in result.stderr
    assert hook.read_bytes() == custom
    assert (data / card_file(FIXTURE_CARD_ID)).read_bytes() == contents
    assert card_repository("rev-parse", "HEAD").stdout == head


def test_card_update_restores_original_file_if_commit_fails(settings, card_repository):
    data = settings.data_dir
    reject = data / ".git" / "hooks" / "commit-msg"
    reject.write_text("#!/bin/sh\necho 'fixture refused commit' >&2\nexit 1\n", encoding="utf-8")
    reject.chmod(0o755)
    head = card_repository("rev-parse", "HEAD").stdout
    contents = (data / card_file(FIXTURE_CARD_ID)).read_bytes()

    result = command("-m", "app", "card-update", str(FIXTURE), "--id", FIXTURE_CARD_ID, "--data-dir", str(data))
    assert result.returncode == 2 and "fixture refused commit" in result.stderr
    assert (data / card_file(FIXTURE_CARD_ID)).read_bytes() == contents
    assert card_repository("rev-parse", "HEAD").stdout == head
    assert card_repository("status", "--porcelain").stdout == ""


@pytest.mark.parametrize("entry_point", ["memory-init", "service"])
def test_single_card_layout_migrates_once(settings, legacy_repository, entry_point):
    data = settings.data_dir
    git = legacy_repository
    old_paths = [LEGACY_CARD, "memory/self.md", "memory/bond.md", "memory/thoughts.json", "memory/diary/example.md"]
    before = {path: (data / path).read_bytes() for path in old_paths}
    old_head = git("rev-parse", "HEAD").stdout
    (data / "memory/shared").mkdir()
    (data / "memory/shared/profile.md").write_text("合成共享画像", encoding="utf-8")
    git("add", "memory/shared/profile.md")

    def start():
        if entry_point == "memory-init":
            result = command("-m", "app", "memory-init", "--data-dir", str(data))
            assert result.returncode == 0, result.stderr
        else:
            assert load_conversation(settings, fake=True).card_id == FIXTURE_CARD_ID

    start()
    assert git("rev-parse", "HEAD^").stdout == old_head
    assert git("log", "-1", "--format=%s").stdout.strip() == "chore: migrate single-card data layout"
    assert read_active_card_id(data) == FIXTURE_CARD_ID
    assert (data / card_file(FIXTURE_CARD_ID)).read_bytes() == before.pop(LEGACY_CARD)
    for old, contents in before.items():
        assert (data / old.replace("memory/", f"memory/{FIXTURE_CARD_ID}/", 1)).read_bytes() == contents
    assert all(not (data / path).exists() for path in old_paths)
    assert git("diff", "--cached", "--name-only").stdout.splitlines() == ["memory/shared/profile.md"]
    assert (data / ".git/hooks/pre-commit").read_bytes() != SINGLE_CARD_HOOK.read_bytes()
    head = git("rev-parse", "HEAD").stdout
    start()
    assert git("rev-parse", "HEAD").stdout == head


def test_failed_migration_restores_legacy_layout_and_can_retry(settings, legacy_repository):
    data = settings.data_dir
    git = legacy_repository
    reject = data / ".git/hooks/commit-msg"
    reject.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    reject.chmod(0o755)
    head = git("rev-parse", "HEAD").stdout
    args = "-m", "app", "memory-init", "--data-dir", str(data)

    assert command(*args).returncode == 2
    assert git("status", "--short", "--untracked-files=no").stdout == ""
    assert git("rev-parse", "HEAD").stdout == head
    assert not (data / ACTIVE_CARD).exists()
    assert not (data / card_file(FIXTURE_CARD_ID)).exists()
    assert (data / "memory/diary/example.md").is_file()
    reject.unlink()
    result = command(*args)
    assert result.returncode == 0, result.stderr
    assert read_active_card_id(data) == FIXTURE_CARD_ID


def test_card_commands_initialize_add_list_and_switch(settings, data_git, card_document):
    data = settings.data_dir
    git = data_git

    def cli(*args):
        result = command("-m", "app", *args, "--data-dir", str(data))
        assert result.returncode == 0, result.stderr
        return result.stdout

    cli("memory-init")
    assert cli("card-list").splitlines() == ["ID\t卡名\t状态"]
    first_id = card_id_for_name("测试角色")
    cli("card-update", str(FIXTURE))
    assert read_active_card_id(data) == first_id
    source = data / "second.json"
    Card(card_document).export(source)
    bad_id = command("-m", "app", "card-update", str(source), "--id", "../bad", "--data-dir", str(data))
    assert bad_id.returncode == 2 and "卡 ID" in bad_id.stderr
    cli("card-update", str(source), "--id", "rain-2")
    assert read_active_card_id(data) == first_id
    assert (data / "memory/rain-2/thoughts.json").read_text(encoding="utf-8") == "[]\n"
    assert (data / "memory/rain-2/diary").is_dir()
    assert cli("card-list").splitlines() == [
        "ID\t卡名\t状态", f"{first_id}\t测试角色\t启用", "rain-2\t小雨\t未启用",
    ]
    head = git("rev-parse", "HEAD").stdout
    unknown = command("-m", "app", "card-switch", "missing", "--data-dir", str(data))
    assert unknown.returncode == 2 and "找不到角色卡" in unknown.stderr
    assert git("rev-parse", "HEAD").stdout == head
    cli("card-switch", "rain-2")
    assert read_active_card_id(data) == "rain-2"
    assert git("diff", "--name-only", "HEAD^", "HEAD").stdout.splitlines() == [ACTIVE_CARD]
    assert cli("card-list").splitlines()[-1] == "rain-2\t小雨\t启用"
    head = git("rev-parse", "HEAD").stdout
    assert "已启用" in cli("card-switch", "rain-2")
    assert git("rev-parse", "HEAD").stdout == head

    (data / ACTIVE_CARD).write_text(first_id + "\n", encoding="utf-8")
    git("add", ACTIVE_CARD)
    refused = git("commit", "-m", "普通提交切卡", check=False)
    assert refused.returncode != 0 and "请使用 card-switch" in refused.stderr
    git("restore", "--staged", "--worktree", ACTIVE_CARD)
    for field in ("self", "bond"):
        path = f"memory/rain-2/{field}.md"
        (data / path).write_text("日" * 3001, encoding="utf-8")
        git("add", path)
        refused = git("commit", "-m", "普通提交过长记忆", check=False)
        assert refused.returncode != 0 and "超过 3000 字" in refused.stderr
        git("restore", "--staged", "--worktree", path)
    assert git("rev-parse", "HEAD").stdout == head


def test_legacy_archive_keeps_first_card_even_after_switch(settings, legacy_repository):
    data = settings.data_dir
    archive = DailyArchive(data, settings.archive_timezone)
    archive.directory.mkdir(parents=True)
    day = archive.directory / "2026-11-26.jsonl"
    user = Message("inner", "qq", "private", settings.owner_id, "old-user", "合成提问", 1795658400, False)
    reply = Message("inner", "qq", "private", "bot", "old-reply", "合成回复", 1795658401, True)
    raw = "".join(json.dumps({
        key: value for key, value in vars(message).items() if key not in {"card_id", "card_name"}
    }, ensure_ascii=False) + "\n" for message in (user, reply)).encode()
    day.write_bytes(raw)
    for args in (
        ("memory-init",), ("card-update", str(FIXTURE), "--id", "second"), ("card-switch", "second"),
    ):
        result = command("-m", "app", *args, "--data-dir", str(data))
        assert result.returncode == 0, result.stderr
    archive = DailyArchive(data, settings.archive_timezone)
    records = list(archive.pending_records({}))
    assert [record.card_id for _, _, record in records] == [FIXTURE_CARD_ID] * 2
    assert [record.card_name for _, _, record in records] == ["小雨"] * 2
    (restored_user, restored_reply), = archive.recent_turns(settings.owner_id, 1, card_id=FIXTURE_CARD_ID)
    assert (restored_user.message_id, restored_reply.message_id) == ("old-user", "old-reply")
    assert archive.recent_turns(settings.owner_id, 1, card_id="second") == []
    assert list(archive.pending_records({day.name: len(raw)})) == []
    assert day.read_bytes() == raw
