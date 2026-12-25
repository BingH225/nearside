import fcntl
import hashlib
import json
import re
from contextlib import contextmanager
from pathlib import Path

LEGACY_CARD = "persona/inner_card.json"
ACTIVE_CARD = "persona/active"
ARCHIVE_DEFAULT = "persona/archive-default.json"
CARD_LOCK = ".git/personal-agent-card-update.lock"
CARD_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")


@contextmanager
def card_read_lock(data_dir: Path):
    try:
        lock = (data_dir / CARD_LOCK).open("r")
    except FileNotFoundError:
        yield
    else:
        with lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            yield


def validate_card_id(card_id: str) -> str:
    if not CARD_ID.fullmatch(card_id):
        raise ValueError("卡 ID 需要 1–64 位小写字母、数字或连字符，首位为字母或数字")
    if card_id == "active":
        raise ValueError("卡 ID active 为启用指针保留")
    return card_id


def card_id_for_name(name: str) -> str:
    return "card-" + hashlib.sha256(name.strip().encode("utf-8")).hexdigest()[:12]


def card_file(card_id: str) -> str:
    return f"persona/{validate_card_id(card_id)}/card.json"


def read_active_card_id(data_dir: Path) -> str | None:
    try:
        value = (data_dir / ACTIVE_CARD).read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    return validate_card_id(value)


def read_archive_default(data_dir: Path) -> tuple[str | None, str | None]:
    try:
        default = json.loads((data_dir / ARCHIVE_DEFAULT).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, None
    if not isinstance(default, dict) or not isinstance(default.get("card_id"), str) or not isinstance(default.get("card_name"), str):
        raise ValueError("旧归档的角色卡元数据格式无效")
    return validate_card_id(default["card_id"]), default["card_name"]
