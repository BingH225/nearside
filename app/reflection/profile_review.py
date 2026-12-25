import argparse
import hashlib
import json
from dataclasses import asdict
from pathlib import Path

from app.config import DEFAULT_DATA_DIR, load_settings
from app.memory.data_repository import commit_reflection, reflection_lock
from app.reflection.files import read_text
from app.reflection.profile import (
    OVERRIDES, PROFILE_JSON, SHARED, Fact, Override, json_text, load_facts, load_overrides, normalize_edit,
)

BASELINE = SHARED / "profile_review.json"


def add_commands(commands) -> None:
    build = commands.add_parser("profile-build", help="立即重建共享画像并运行隐私门控")
    build.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    review = commands.add_parser("profile-review", help="查看共享画像自上次审核以来的新增和改动")
    review.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    actions = review.add_subparsers(dest="profile_action")
    edit = actions.add_parser("set", help="保存一条事实的删除或改写")
    edit.add_argument("key")
    change = edit.add_mutually_exclusive_group(required=True)
    change.add_argument("--remove", action="store_true")
    change.add_argument("--text")
    done = actions.add_parser("done", help="记下当前审核基线")
    for action in (edit, done):
        action.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)


def _fingerprint(fact: Fact) -> str:
    return hashlib.sha256(json_text(asdict(fact)).encode("utf-8")).hexdigest()


def _show_changes(facts: dict[str, Fact], baseline: dict[str, str]) -> None:
    count = 0
    for key, fact in facts.items():
        if baseline.get(key) == _fingerprint(fact):
            continue
        status = "改动" if key in baseline else "新增"
        privacy = fact.privacy + (f"／{fact.gate_category}" if fact.gate_category else "")
        timing = "稳定" if fact.timing == "stable" else f"{fact.start_date} 至 {fact.end_date}"
        ids = ", ".join(str(memory_id) for memory_id in fact.memory_ids)
        print(f"{status}\t{key}\t{privacy}\t{timing}\t记忆 {ids}\t{fact.section} / {fact.topic}\t{fact.text}")
        count += 1
    if not count:
        print("没有新增或改动的画像事实。")


def review(args: argparse.Namespace) -> None:
    data = args.data_dir.resolve()
    with reflection_lock(data) as acquired:
        if not acquired:
            raise ValueError("已有夜间反思或画像任务在运行")
        profile = read_text(data / PROFILE_JSON)
        if profile is None and args.profile_action is not None:
            raise ValueError("还没有可审核的画像，请先运行 profile-build")
        facts = load_facts(profile)
        if args.profile_action == "set":
            old = read_text(data / OVERRIDES)
            overrides = load_overrides(old)
            key = args.key
            if key in overrides:
                anchor = overrides[key].anchor
            elif key in facts:
                anchor = facts[key].anchor
            else:
                raise ValueError("找不到画像条目键")
            text = None if args.remove else normalize_edit(args.text, load_settings(data).user_name)
            overrides[key] = Override(anchor, text)
            updated = json_text({name: asdict(value) for name, value in sorted(overrides.items())})
            commit_reflection(data, {OVERRIDES.as_posix(): (old, updated)}, "chore: update shared profile override")
            print(f"已保存覆盖 {key}，下次生成画像时应用。")
            return
        old = read_text(data / BASELINE)
        if args.profile_action == "done":
            updated = json_text({key: _fingerprint(facts[key]) for key in sorted(facts)})
            commit_reflection(data, {BASELINE.as_posix(): (old, updated)}, "chore: record shared profile review")
            print("已记下当前画像的审核基线。")
            return
        baseline = json.loads(old) if old is not None else {}
        if not isinstance(baseline, dict) or any(not isinstance(value, str) for value in baseline.values()):
            raise ValueError("画像审核基线格式无效")
        _show_changes(facts, baseline)
