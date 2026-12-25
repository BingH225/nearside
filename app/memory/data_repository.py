import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import zlib
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from app.memory.store import memory_cleanup_state
from app.persona.card import Card
from app.persona.registry import (
    ACTIVE_CARD, ARCHIVE_DEFAULT, CARD_LOCK, LEGACY_CARD, card_file, card_id_for_name, card_read_lock,
    read_active_card_id, validate_card_id,
)

MEMORY_FILES = {"self.md": "", "bond.md": "", "thoughts.json": "[]\n"}
HOOK_SOURCE = Path(__file__).with_name("data_pre_commit.py")
# Exact bytes of the original and single-card update hooks.
LEGACY_HOOK_HASHES = {
    "429b15d4d66391aaf7e71f4ee81ea4a8b2d30cba00698951d63678691957ded1",
    "0c99b37a01624334516c189284ab2f10db1d385c0333d51743289c591539bec2",
}
REPOSITORY_MARKER = "personal-agent.dataRepository"
DATA_COMMIT = "PERSONAL_AGENT_DATA_COMMIT"


class DataCommitError(ValueError):
    pass


class UnsafeReflectionRollback(ValueError):
    pass


class CoreCardRestoreError(ValueError):
    def __init__(self, count: int) -> None:
        super().__init__("核心角色卡恢复失败")
        self.count = count


def _git(
    data_dir: Path, *args: str, check: bool = True, authorization: str | None = None, raw: bool = False,
) -> subprocess.CompletedProcess:
    result = subprocess.run(
        ["git", "-C", str(data_dir), "--literal-pathspecs", *args],
        capture_output=True, text=not raw, errors=None if raw else "surrogateescape", check=False,
        env=None if authorization is None else {**os.environ, DATA_COMMIT: authorization},
    )
    if check and result.returncode:
        error = result.stderr.decode("utf-8", errors="replace") if raw else result.stderr
        raise ValueError(error.strip() or f"git {args[0]} 失败")
    return result


def _require_data_repository(data_dir: Path) -> Path:
    git_dir = data_dir / ".git"
    if not git_dir.exists() and not git_dir.is_symlink():
        raise ValueError("数据仓库未初始化，请先运行 memory-init")
    if (
        not git_dir.is_dir() or git_dir.is_symlink()
        or _git(data_dir, "config", "--local", "--get", REPOSITORY_MARKER, check=False).stdout.strip()
        != "true"
    ):
        raise ValueError("数据目录已有 Git 仓库，请使用独立的 Nearside 数据目录")
    return git_dir


@contextmanager
def _write_lock(data_dir: Path):
    # Keep readers out until both the Git commit and any rollback have finished.
    with (data_dir / CARD_LOCK).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _install_hook(data_dir: Path, git_dir: Path) -> None:
    if _git(data_dir, "config", "--get", "core.hooksPath").stdout.strip() != ".git/hooks":
        raise ValueError("数据仓库的 core.hooksPath 必须指向 .git/hooks")
    hook = git_dir / "hooks" / "pre-commit"
    if hook.parent.is_symlink() or hook.is_symlink() or (hook.exists() and not hook.is_file()):
        raise ValueError("数据仓库已有自定义 pre-commit 钩子")
    content = HOOK_SOURCE.read_bytes()
    if hook.is_file():
        installed = hook.read_bytes()
        if installed == content:
            hook.chmod(0o755)
            return
        if hashlib.sha256(installed).hexdigest() not in LEGACY_HOOK_HASHES:
            raise ValueError("数据仓库已有自定义 pre-commit 钩子")
    hook.parent.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=hook.parent) as scratch:
        replacement = Path(scratch) / hook.name
        replacement.write_bytes(content)
        replacement.chmod(0o755)
        replacement.replace(hook)


def _worktree_path(data_dir: Path, name: str, *, directory: bool = False) -> Path:
    path = data_dir / name
    for part in (path, *path.parents):
        if part == data_dir:
            break
        if part.is_symlink():
            raise ValueError(f"{name} 不能通过符号链接访问")
    if path.exists() and not (path.is_dir() if directory else path.is_file()):
        raise ValueError(f"{name} 必须为普通{'目录' if directory else '文件'}")
    return path


def _commit_changes(
    data_dir: Path, scratch: Path, operation: str, card_id: str, changes: dict[str, Path | None], message: str,
) -> bool:
    tracked = set(_git(data_dir, "ls-files", "-z", "--", *changes).stdout.split("\0"))
    if _git(data_dir, "diff", "--cached", "--name-only", "--no-renames", "--", *changes).stdout:
        raise ValueError("数据提交涉及已暂存的文件，请先处理这些暂存改动")

    blobs = {}
    for name, replacement in changes.items():
        target = _worktree_path(data_dir, name)
        if replacement is None:
            if name in tracked:
                blobs[name] = None
        else:
            if target.exists():
                if operation not in ("switch", "update", "reflect"):
                    raise ValueError(f"{name} 已存在，请先处理该文件再重试")
                replacement.chmod(stat.S_IMODE(target.stat().st_mode))
            blobs[name] = _git(data_dir, "hash-object", f"--path={name}", "--", str(replacement)).stdout.strip()
    with ExitStack() as rollback:
        if operation in ("add", "migrate"):
            diary = _worktree_path(data_dir, f"memory/{card_id}/diary", directory=True)
            diary.mkdir(parents=True, exist_ok=True)
        for index, (name, replacement) in enumerate(changes.items()):
            target = data_dir / name
            existed = target.exists()
            if target.exists():
                backup = scratch / f"backup-{index}"
                if replacement is None:
                    target.replace(backup)
                else:
                    shutil.copy2(target, backup)
                rollback.callback(backup.replace, target)
            if replacement is not None:
                target.parent.mkdir(parents=True, exist_ok=True)
                replacement.replace(target)
                if not existed:
                    rollback.callback(target.unlink, missing_ok=True)

        new_files = [name for name in blobs if name not in tracked]
        if new_files:
            # Git needs new paths in its index before commit --only can select them.
            rollback.callback(_git, data_dir, "rm", "--cached", "--ignore-unmatch", "-f", "--", *new_files)
            _git(data_dir, "add", "-N", "-f", "--", *new_files)
        if not new_files and not _git(data_dir, "diff", "--name-only", "HEAD", "--", *blobs).stdout:
            rollback.pop_all()
            return False

        authorization = (
            None if operation == "reflect" else json.dumps({"operation": operation, "id": card_id, "files": blobs})
        )
        result = _git(
            data_dir, "-c", "user.name=Personal Agent", "-c", "user.email=personal-agent@localhost",
            "-c", "commit.gpgSign=false", "commit", "--quiet", "--only", "-m", message, "--", *blobs,
            check=False, authorization=authorization,
        )
        if result.returncode:
            raise DataCommitError(result.stderr.strip() or "git commit 失败")
        rollback.pop_all()
    return True


def _card_memory(card_id: str, scratch: Path, legacy: Path | None = None) -> dict[str, Path | None]:
    changes: dict[str, Path | None] = {}
    for name, initial in MEMORY_FILES.items():
        replacement = scratch / name
        source = _worktree_path(legacy, f"memory/{name}") if legacy is not None else None
        if source is not None and source.is_file():
            shutil.copy2(source, replacement)
            changes[f"memory/{name}"] = None
        else:
            replacement.write_text(initial, encoding="utf-8")
        changes[f"memory/{card_id}/{name}"] = replacement
    if legacy is not None:
        diary = legacy / "memory" / "diary"
        if diary.is_symlink():
            raise ValueError("memory/diary 不能是符号链接")
        for index, path in enumerate(sorted(diary.rglob("*"))):
            if path.is_dir() and not path.is_symlink():
                continue
            name = path.relative_to(legacy).as_posix()
            replacement = scratch / f"diary-{index}"
            shutil.copy2(_worktree_path(legacy, name), replacement)
            changes[name] = None
            changes[f"memory/{card_id}/diary/{path.relative_to(diary).as_posix()}"] = replacement
    return changes


def _activation(scratch: Path, card_id: str, name: str) -> dict[str, Path]:
    active = scratch / "active"
    active.write_text(card_id + "\n", encoding="utf-8")
    default = scratch / "archive-default.json"
    default.write_text(json.dumps({"card_id": card_id, "card_name": name}, ensure_ascii=False) + "\n", encoding="utf-8")
    return {ARCHIVE_DEFAULT: default, ACTIVE_CARD: active}


def _load_card(path: Path) -> Card:
    try:
        return Card.load(path)
    except (TypeError, RecursionError, zlib.error) as exc:
        raise ValueError("角色卡数据无效") from exc


def _migrate(data_dir: Path, git_dir: Path) -> None:
    if read_active_card_id(data_dir) is not None:
        return
    legacy = _worktree_path(data_dir, LEGACY_CARD)
    old_paths = [LEGACY_CARD, *(f"memory/{name}" for name in MEMORY_FILES), "memory/diary/"]
    tracked = _git(data_dir, "ls-files", "-z", "--", *old_paths).stdout.split("\0")
    for name in tracked:
        if name and not _worktree_path(data_dir, name).is_file():
            raise ValueError(f"迁移前请恢复数据仓库中缺失的 {name}")
    if not legacy.is_file():
        return

    card = _load_card(legacy)
    name = card.text("name")
    card_id = card_id_for_name(name)
    with TemporaryDirectory(dir=git_dir, prefix="card-migrate-") as directory:
        scratch = Path(directory)
        replacement = scratch / "card.json"
        shutil.copy2(legacy, replacement)
        changes = {
            LEGACY_CARD: None, card_file(card_id): replacement,
            **_card_memory(card_id, scratch, data_dir), **_activation(scratch, card_id, name),
        }
        _commit_changes(data_dir, scratch, "migrate", card_id, changes, "chore: migrate single-card data layout")


def _installed_cards(data_dir: Path) -> list[str]:
    paths = _git(data_dir, "ls-tree", "-r", "--name-only", "-z", "HEAD", "--", "persona/", check=False)
    return [
        parts[1] for path in paths.stdout.split("\0")
        if len(parts := path.split("/")) == 3 and parts[2] == "card.json"
    ]


def init_data_repository(data_dir: Path) -> Path:
    git_dir = data_dir / ".git"
    if not git_dir.exists() and not git_dir.is_symlink():
        _git(data_dir, "init", "--quiet", "--template=")
        _git(data_dir, "config", "--local", REPOSITORY_MARKER, "true")
        _git(data_dir, "config", "--local", "core.hooksPath", ".git/hooks")
    else:
        _require_data_repository(data_dir)

    with _write_lock(data_dir):
        _install_hook(data_dir, git_dir)
        exclude = git_dir / "info" / "exclude"
        exclude.parent.mkdir(exist_ok=True)
        try:
            with exclude.open("x", encoding="utf-8") as file:
                file.write("/*\n!/persona/\n!/memory/\n")
        except FileExistsError:
            pass
        _migrate(data_dir, git_dir)
    return git_dir


def prepare_card_repository(data_dir: Path) -> None:
    if (data_dir / LEGACY_CARD).is_file():
        init_data_repository(data_dir)


def update_card(data_dir: Path, source: Path, card_id: str | None = None) -> tuple[str, str, bool]:
    git_dir = _require_data_repository(data_dir)
    card = _load_card(source)
    name = card.text("name")
    card_id = card_id_for_name(name) if card_id is None else validate_card_id(card_id)
    with _write_lock(data_dir):
        _install_hook(data_dir, git_dir)
        _migrate(data_dir, git_dir)
        installed = _installed_cards(data_dir)
        with TemporaryDirectory(dir=git_dir, prefix="card-update-") as directory:
            scratch = Path(directory)
            replacement = scratch / "card.json"
            card.export(replacement)
            changes: dict[str, Path | None] = {card_file(card_id): replacement}
            new = card_id not in installed
            if new:
                changes.update(_card_memory(card_id, scratch))
                if not installed:
                    changes.update(_activation(scratch, card_id, name))
            committed = _commit_changes(
                data_dir, scratch, "add" if new else "update", card_id, changes,
                f"chore: {'add' if new else 'update'} persona card {card_id}",
            )
    return card_id, " ".join(name.split()), committed


def switch_card(data_dir: Path, card_id: str) -> bool:
    git_dir = _require_data_repository(data_dir)
    validate_card_id(card_id)
    with _write_lock(data_dir):
        _install_hook(data_dir, git_dir)
        _migrate(data_dir, git_dir)
        if card_id not in _installed_cards(data_dir):
            raise ValueError(f"找不到角色卡 {card_id}")
        _load_card(_worktree_path(data_dir, card_file(card_id)))
        with TemporaryDirectory(dir=git_dir, prefix="card-switch-") as directory:
            scratch = Path(directory)
            replacement = scratch / "active"
            replacement.write_text(card_id + "\n", encoding="utf-8")
            return _commit_changes(
                data_dir, scratch, "switch", card_id, {ACTIVE_CARD: replacement}, f"chore: switch persona card to {card_id}",
            )


def list_cards(data_dir: Path) -> list[tuple[str, str, bool]]:
    _require_data_repository(data_dir)
    with card_read_lock(data_dir):
        active = read_active_card_id(data_dir)
        return [
            (card_id, " ".join(_load_card(_worktree_path(data_dir, card_file(card_id))).text("name").split()), card_id == active)
            for card_id in _installed_cards(data_dir)
        ]


@contextmanager
def reflection_lock(data_dir: Path):
    git_dir = _require_data_repository(data_dir)
    with (git_dir / "personal-agent-reflection.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def reflection_card_ids(data_dir: Path) -> list[str]:
    with card_read_lock(data_dir):
        return _installed_cards(data_dir)


def restore_core_cards(data_dir: Path) -> int:
    _require_data_repository(data_dir)
    with _write_lock(data_dir):
        paths = [card_file(card_id) for card_id in _installed_cards(data_dir)]
        if not paths:
            return 0
        changed = set()
        for flags in ((), ("--cached", "HEAD")):
            result = _git(data_dir, "diff", "--no-ext-diff", "--no-textconv", "--name-only",
                          "--no-renames", "-z", *flags, "--", *paths)
            changed.update(path for path in result.stdout.split("\0") if path)
        if changed:
            restore = _git(
                data_dir, "restore", "--source=HEAD", "--staged", "--worktree", "--", *sorted(changed), check=False,
            )
            if restore.returncode:
                raise CoreCardRestoreError(len(changed))
        return len(changed)


def reflection_card_names(data_dir: Path) -> tuple[str, ...]:
    with card_read_lock(data_dir):
        return tuple(
            _load_card(_worktree_path(data_dir, card_file(card_id))).text("name").strip()
            for card_id in _installed_cards(data_dir)
        )


def reflection_commit_exists(data_dir: Path, day: str) -> bool:
    marker = f"Reflection-Date: {day}"
    result = _git(
        data_dir, "log", "--format=%B", "--fixed-strings", f"--grep={marker}", "HEAD", "--", "memory/",
    )
    return marker in result.stdout.splitlines()


def rollback_card_reflection(data_dir: Path, card_id: str) -> bool:
    paths = [f"memory/{validate_card_id(card_id)}/{name}" for name in ("self.md", "bond.md")]
    db_uri = (data_dir / "db" / "memory.sqlite").resolve().as_uri() + "?mode=rw"
    # A deletion can enqueue cleanup while reflection_lock is held. Serialize that write with rollback.
    with closing(sqlite3.connect(db_uri, uri=True)) as db:
        db.execute("BEGIN IMMEDIATE")
        generation, pending = memory_cleanup_state(db)
        with card_read_lock(data_dir):
            history = _git(
                data_dir, "log", "--format=%H%x00%B%x00", "--grep=^Reflection-Date: ", "HEAD", "--", *paths,
            ).stdout.split("\0")
            candidate = next((
                (sha.strip(), body) for sha, body in zip(history[::2], history[1::2])
                if re.search(r"^Reflection-Date: \d{4}-\d{2}-\d{2}$", body, re.MULTILINE)
            ), None)
            if candidate is None:
                return False
            revision, body = candidate
            parent = f"{revision}^"
            later_cleanup = _git(
                data_dir, "log", "-1", "--format=%H", "--grep=^Memory-Cleanup: ", f"{parent}..HEAD",
            ).stdout
            marker = f"Reflection-Cleanup: {generation}"
            markers = [line for line in body.splitlines() if line.startswith("Reflection-Cleanup: ")]
            matches = markers == [marker] or (not markers and generation == 0)
            if pending or later_cleanup or not matches:
                raise UnsafeReflectionRollback
            files = {}
            for name in paths:
                target = _worktree_path(data_dir, name)
                current = target.read_bytes().decode("utf-8") if target.is_file() else None
                exists = _git(data_dir, "ls-tree", parent, "--", name).stdout
                previous = (
                    _git(data_dir, "cat-file", "blob", f"{parent}:{name}", raw=True).stdout.decode("utf-8")
                    if exists else None
                )
                if generation and name.endswith("/self.md") and previous and previous != current:
                    # Cleanup covers bond.md but does not certify an older self.md carried into this snapshot.
                    last_edit = _git(data_dir, "log", "-1", "--format=%B", parent, "--", name).stdout
                    if marker not in last_edit.splitlines():
                        raise UnsafeReflectionRollback
                files[name] = current, previous
        return commit_reflection(
            data_dir, files, f"fix: roll back persona reflection for {card_id}\n\nReflection-Rollback: {revision}",
        )


def commit_reflection(data_dir: Path, files: dict[str, tuple[str | None, str | None]], message: str) -> bool:
    if not files:
        return False
    if any(not name.startswith("memory/") for name in files):
        raise ValueError("反思只允许提交 memory/ 下的文件")
    git_dir = _require_data_repository(data_dir)
    with _write_lock(data_dir), TemporaryDirectory(dir=git_dir, prefix="reflect-") as directory:
        hook = git_dir / "hooks" / "pre-commit"
        if _git(data_dir, "config", "--get", "core.hooksPath").stdout.strip() != ".git/hooks" or not (
            hook.is_file() and os.access(hook, os.X_OK)
        ):
            raise ValueError("数据仓库 pre-commit 钩子不可用")
        scratch = Path(directory)
        changes = {}
        for index, (name, (old, new)) in enumerate(files.items()):
            target = _worktree_path(data_dir, name)
            current = target.read_bytes().decode("utf-8") if target.is_file() else None
            if current != old:
                raise ValueError("生成反思期间记忆文件发生变化")
            if current != new:
                if new is None:
                    changes[name] = None
                    continue
                replacement = scratch / str(index)
                replacement.write_text(new, encoding="utf-8")
                changes[name] = replacement
        return bool(changes) and _commit_changes(data_dir, scratch, "reflect", "", changes, message)


def committed_files_match(data_dir: Path, files: dict[str, str]) -> bool:
    with card_read_lock(data_dir):
        for name, text in files.items():
            result = subprocess.run(
                ["git", "-C", str(data_dir), "cat-file", "blob", f"HEAD:{name}"],
                capture_output=True, check=False,
            )
            if result.returncode or result.stdout != text.encode("utf-8"):
                return False
    return True
