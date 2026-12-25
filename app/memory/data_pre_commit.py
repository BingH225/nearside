#!/usr/bin/env python3
# personal-agent data repository hook
from __future__ import annotations

import json
import os
import re
import subprocess
import sys

LEGACY_CARD = "persona/inner_card.json"
ACTIVE = "persona/active"
ARCHIVE_DEFAULT = "persona/archive-default.json"
CARD_PATH = re.compile(r"persona/[^/]+/card\.json")
LIMITED_PATH = re.compile(r"memory/(?:[^/]+/)?(?:self|bond)\.md")
MEMORY_FILES = ("self.md", "bond.md", "thoughts.json")
MAX_CHARS = 3000


def _staged_entry(path: str) -> bytes:
    return subprocess.check_output(["git", "--literal-pathspecs", "ls-files", "--stage", "-z", "--", path])


def _authorized(changed: set[str]) -> str | None:
    try:
        authorization = json.loads(os.environ["PERSONAL_AGENT_DATA_COMMIT"])
        operation, card_id, files = authorization["operation"], authorization["id"], authorization["files"]
    except (KeyError, ValueError, TypeError):
        return None
    if not isinstance(card_id, str) or card_id == "active" or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", card_id):
        return None
    if not isinstance(files, dict) or changed != files.keys():
        return None

    card = f"persona/{card_id}/card.json"
    memory = {f"memory/{card_id}/{name}" for name in MEMORY_FILES}
    previous_active = subprocess.run(
        ["git", "cat-file", "-e", f"HEAD:{ACTIVE}"], capture_output=True, check=False,
    ).returncode == 0
    if operation == "update":
        valid = changed == {card} and files[card] is not None
    elif operation == "switch":
        valid = previous_active and changed == {ACTIVE} and files[ACTIVE] is not None
    elif operation in ("add", "migrate"):
        required = {card} | memory
        if not previous_active:
            required |= {ACTIVE, ARCHIVE_DEFAULT}
        extra = changed - required
        valid = required <= changed and all(files[path] is not None for path in required)
        if operation == "migrate":
            legacy_files = {LEGACY_CARD} | {f"memory/{name}" for name in MEMORY_FILES}
            valid = valid and not previous_active and all(
                (files[path] is None if path in legacy_files or path.startswith("memory/diary/")
                 else path.startswith(f"memory/{card_id}/diary/") and files[path] is not None)
                for path in extra
            )
        else:
            valid = valid and not extra
    else:
        return None
    if not valid:
        return None

    for path, expected in files.items():
        entry = _staged_entry(path)
        if expected is None:
            verified = not entry
        else:
            mode, blob, stage = entry.partition(b"\t")[0].split() if entry else (b"", b"", b"")
            verified = mode in (b"100644", b"100755") and stage == b"0" and os.fsdecode(blob) == expected
        if not verified:
            sys.exit("暂存区与角色卡命令校验的内容不一致")
    return operation


def main() -> None:
    output = subprocess.check_output(["git", "diff", "--cached", "--no-renames", "--name-only", "-z"])
    changed = {os.fsdecode(path) for path in output.split(b"\0") if path}
    if any(not name.startswith(("persona/", "memory/")) for name in changed):
        sys.exit("数据仓库只允许提交 persona/ 和 memory/ 下的文件")

    changes_card = LEGACY_CARD in changed or any(CARD_PATH.fullmatch(path) for path in changed)
    operation = None
    if changes_card or changed & {ACTIVE, ARCHIVE_DEFAULT}:
        operation = _authorized(changed)
        if operation is None:
            if changes_card:
                sys.exit("只读核心角色卡，请使用 card-update 单独提交")
            sys.exit("启用指针受保护，请使用 card-switch 切换角色卡")

    for path in changed:
        if not LIMITED_PATH.fullmatch(path):
            continue
        if operation == "migrate" and path in ("memory/self.md", "memory/bond.md"):
            continue
        staged = subprocess.run(["git", "cat-file", "blob", f":{path}"], capture_output=True, check=False)
        if staged.returncode:
            sys.exit(f"请保留 {path}")
        try:
            text = staged.stdout.decode("utf-8")
        except UnicodeDecodeError:
            sys.exit(f"{path} 必须为 UTF-8")
        if len(text) > MAX_CHARS:
            sys.exit(f"{path} 超过 {MAX_CHARS} 字")


if __name__ == "__main__":
    main()
