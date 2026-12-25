import os
import re
import stat
from dataclasses import dataclass
from datetime import time, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from app.config import DEFAULT_SEEN_LIMIT, CatchupSettings
from app.web.config import WebSettings

DEFAULT_DATA_DIR = Path(os.environ.get("PA_CLONE_DATA_DIR", "clone-data"))
OWNER_WITHOUT_QQ = "owner"
ASSISTANT_DB = Path("db/clone.sqlite")
INNER_ARTIFACTS = ("persona/inner_card.json", "db/memory.sqlite", "memory/self.md")


def overlaps(left: Path, right: Path) -> bool:
    return left.is_relative_to(right) or right.is_relative_to(left)


def isolated_root(directory: Path, *, shared: bool = False) -> Path:
    root = directory.resolve()
    inner_roots = {Path("data"), Path(__file__).resolve().parents[2] / "data", Path("/data")}
    if inner_dir := os.environ.get("PA_DATA_DIR"):
        inner_roots.add(Path(inner_dir))
    if any(overlaps(root, path.resolve()) for path in inner_roots):
        raise ValueError("分身目录必须与对内 bot 数据目录分开")
    for parent in (root, *root.parents):
        if any((parent / name).exists() for name in INNER_ARTIFACTS):
            raise ValueError("分身目录不能使用对内 bot 数据")
        if (shared or parent != root) and (parent / "config.yaml").exists():
            raise ValueError("分身目录不能与现有 bot 数据目录嵌套")
    return root


def local_path(root: Path, relative: Path, *, directory: bool = False) -> Path:
    """Check each component before opening a file or creating an archive."""
    if relative.is_absolute() or not relative.parts or ".." in relative.parts:
        raise ValueError("分身文件必须位于指定目录内")
    if root.resolve() != root:
        raise ValueError("分身数据或共享目录发生变化，不允许链接")
    path = root
    for index, part in enumerate(relative.parts, 1):
        path /= part
        try:
            info = path.lstat()
        except FileNotFoundError:
            break
        if directory or index < len(relative.parts):
            valid = stat.S_ISDIR(info.st_mode)
        else:
            valid = stat.S_ISREG(info.st_mode) and info.st_nlink == 1
        if not valid:
            raise ValueError(f"分身路径必须是本目录内的普通文件或目录，不允许链接：{relative}")
    return root / relative


def archive_path(root: Path) -> Path:
    directory = local_path(root, Path("archive/raw"), directory=True)
    for path in directory.glob("????-??-??.jsonl"):
        local_path(root, path.relative_to(root))
    return directory


def assistant_db_path(root: Path) -> Path:
    path = local_path(root, ASSISTANT_DB)
    for suffix in ("-journal", "-wal", "-shm"):
        local_path(root, ASSISTANT_DB.with_name(ASSISTANT_DB.name + suffix))
    return path


def mapping(value: object, name: str, allowed: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{name} 必须是映射")
    if value.keys() - set(allowed.split()):
        raise ValueError(f"{name} 含有分身不支持的配置项（分身禁止预设及私有数据路径配置）")
    return value


def qq_id(value: object, name: str) -> str:
    if not re.fullmatch(r"[1-9][0-9]*", str(value)):
        raise ValueError(f"{name} 必须是 QQ 号")
    return str(value)


@dataclass(frozen=True)
class AssistantSettings:
    timezone: ZoneInfo = ZoneInfo("Asia/Shanghai")
    reminder_catchup: timedelta = timedelta(hours=12)
    summary_enabled: bool = True
    summary_time: time = time(6)
    summary_greeting: bool = False


@dataclass(frozen=True)
class CalendarSettings:
    provider: str = "none"
    ics_path: Path | None = None


@dataclass(frozen=True)
class TurnstileSettings:
    enabled: bool = False
    site_key: str = ""


@dataclass(frozen=True)
class VisitorSettings:
    enabled: bool = False
    max_messages: int = 30
    min_interval_seconds: int = 3
    idle_timeout_seconds: int = 86400
    daily_sessions_per_ip: int = 10
    daily_message_budget: int = 300
    max_message_chars: int = 500
    max_concurrent_replies: int = 2
    public_max_chars: int = 6000
    turnstile: TurnstileSettings = TurnstileSettings()


@dataclass(frozen=True)
class CloneSettings:
    data_dir: Path
    owner_id: str
    owner_name: str
    friend_ids: frozenset[str]
    card: Path
    shared_dir: Path | None
    history_turns: int
    account_id: str | None
    onebot_url: str | None
    reconnect_seconds: float
    action_timeout_seconds: float
    seen_limit: int
    catchup: CatchupSettings
    base_url: str
    model: str
    llm_timeout_seconds: float
    archive_timezone: ZoneInfo
    log_level: str
    assistant: AssistantSettings = AssistantSettings()
    calendar: CalendarSettings = CalendarSettings()
    onebot_enabled: bool = True
    web: WebSettings = WebSettings(port=8081)
    visitors: VisitorSettings = VisitorSettings()


def assistant_settings(config: object) -> AssistantSettings:
    values = mapping(
        config, "assistant", "timezone reminder_catchup_hours summary_enabled summary_time summary_greeting",
    )
    try:
        zone = ZoneInfo(values.get("timezone", "Asia/Shanghai"))
    except (TypeError, ValueError, ZoneInfoNotFoundError):
        raise ValueError("assistant.timezone 必须是有效的 IANA 时区") from None
    hours = values.get("reminder_catchup_hours", 12)
    try:
        if type(hours) not in (int, float) or hours < 0:
            raise ValueError
        catchup = timedelta(hours=hours)
    except (ValueError, OverflowError):
        raise ValueError("assistant.reminder_catchup_hours 必须是非负数") from None
    summary_time = values.get("summary_time", "06:00")
    if not isinstance(summary_time, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", summary_time):
        raise ValueError('assistant.summary_time（每日最早发送时间）必须是 "HH:MM" 格式')
    enabled = values.get("summary_enabled", True)
    greeting = values.get("summary_greeting", False)
    if type(enabled) is not bool or type(greeting) is not bool:
        raise ValueError("assistant.summary_enabled 和 summary_greeting 必须是布尔值")
    return AssistantSettings(zone, catchup, enabled, time.fromisoformat(summary_time), greeting)


def calendar_settings(config: object, root: Path) -> CalendarSettings:
    values = mapping(config, "calendar", "provider ics_path")
    provider = values.get("provider", "none")
    if provider not in ("none", "ics_file"):
        raise ValueError("calendar.provider 必须是 none 或 ics_file")
    value = values.get("ics_path")
    if value is None and provider == "none":
        return CalendarSettings()
    if not isinstance(value, str) or Path(value).suffix.lower() != ".ics":
        raise ValueError("分身 calendar.ics_path 必须是数据目录内的相对 .ics 路径")
    path = Path(value)
    file = local_path(root, path)
    if provider == "ics_file" and not file.is_file():
        raise ValueError(f"缺少分身日程文件 {path}")
    return CalendarSettings(provider, path)


def visitor_settings(config: object) -> VisitorSettings:
    defaults = VisitorSettings()
    limits = (
        "max_messages min_interval_seconds idle_timeout_seconds daily_sessions_per_ip "
        "daily_message_budget max_message_chars max_concurrent_replies public_max_chars"
    )
    values = mapping(config, "visitors", f"enabled turnstile {limits}")
    turnstile = mapping(values.get("turnstile", {}), "visitors.turnstile", "enabled site_key")
    enabled = values.get("enabled", defaults.enabled)
    challenge = turnstile.get("enabled", False)
    site_key = turnstile.get("site_key", "")
    if type(enabled) is not bool or type(challenge) is not bool:
        raise ValueError("visitors.enabled 和 visitors.turnstile.enabled 必须是布尔值")
    if not isinstance(site_key, str):
        raise ValueError("visitors.turnstile.site_key 必须是字符串")
    bounds = {}
    for name in limits.split():
        value = values.get(name, getattr(defaults, name))
        minimum = 0 if name == "min_interval_seconds" else 1
        if type(value) is not int or not minimum <= value <= 2**31 - 1:
            raise ValueError(f"visitors.{name} 必须是至少为 {minimum} 的有效整数")
        bounds[name] = value
    return VisitorSettings(enabled=enabled, turnstile=TurnstileSettings(challenge, site_key.strip()), **bounds)


def load_settings(directory: Path) -> CloneSettings:
    root = isolated_root(directory)
    config_file = local_path(root, Path("config.yaml"))
    if not config_file.is_file():
        raise ValueError("缺少分身 config.yaml，请先运行 python -m app clone init")
    config = mapping(
        yaml.safe_load(config_file.read_text(encoding="utf-8")), "分身 config.yaml",
        "bot owner contacts onebot catchup llm conversation persona shared_dir archive_timezone log_level "
        "assistant calendar web visitors",
    )
    if config.get("bot") != "clone":
        raise ValueError("分身 config.yaml 必须设置 bot: clone")

    persona = mapping(config.get("persona", {}), "persona", "card")
    if not isinstance(persona.get("card"), str) or not persona["card"].strip():
        raise ValueError("请在 persona.card 配置分身自己的 V2/V3 角色卡")
    card_path = Path(persona["card"])
    if not card_path.is_relative_to("persona") or card_path.suffix.lower() not in (".json", ".png"):
        raise ValueError("分身角色卡必须是 persona/ 下的相对 JSON 或 PNG 路径")
    card = local_path(root, card_path)
    if not card.is_file():
        raise ValueError(f"缺少分身角色卡 {card_path}，请放入自己的 V2/V3 JSON 或 PNG 角色卡")
    local_path(root, Path(".env"))
    archive_path(root)
    assistant_db_path(root)

    shared_dir = None
    value = config.get("shared_dir", os.environ.get("PA_SHARED_DIR"))
    if value is not None:
        if not isinstance(value, str) or not Path(value).is_absolute():
            raise ValueError("shared_dir 必须是单独的绝对目录或 null")
        shared_dir = isolated_root(Path(value), shared=True)
        if overlaps(root, shared_dir):
            raise ValueError("共享画像目录必须与分身数据目录分开")
        local_path(shared_dir, Path("profile.md"))

    owner = mapping(config.get("owner", {}), "owner", "qq_id name")
    onebot = mapping(
        config.get("onebot", {}), "onebot", "enabled qq_id url reconnect_seconds action_timeout_seconds seen_limit",
    )
    web = WebSettings(**({"port": 8081} | mapping(
        config.get("web", {}), "web", "enabled host port secure_cookie async_replies",
    )))
    onebot_enabled = onebot.get("enabled", True)
    if type(onebot_enabled) is not bool:
        raise ValueError("onebot.enabled 必须是布尔值")
    owner_id = (
        qq_id(owner.get("qq_id"), "owner.qq_id") if onebot_enabled or owner.get("qq_id") else OWNER_WITHOUT_QQ
    )
    account_id = qq_id(onebot.get("qq_id"), "onebot.qq_id") if onebot_enabled or onebot.get("qq_id") else None
    onebot_url = None
    if onebot_enabled:
        onebot_url = onebot.get("url")
        url = urlsplit(onebot_url) if isinstance(onebot_url, str) else None
        if url is None or url.scheme not in ("ws", "wss") or not url.hostname:
            raise ValueError("onebot.url 必须是 WebSocket 地址")
    contacts = config.get("contacts", [])
    if not isinstance(contacts, list):
        raise ValueError("contacts 必须是联系人 QQ 号列表")
    friend_ids = frozenset(qq_id(value, "contacts") for value in contacts)
    if account_id == owner_id or account_id in friend_ids:
        raise ValueError("分身小号必须与 owner 和联系人 QQ 号不同")

    catchup = CatchupSettings(**mapping(config.get("catchup", {}), "catchup", "enabled count max_age_minutes"))
    if type(catchup.enabled) is not bool or type(catchup.count) is not int or catchup.count < 1:
        raise ValueError("catchup.enabled 必须是布尔值，catchup.count 必须是正整数")
    if type(catchup.max_age_minutes) is not int or catchup.max_age_minutes < 0:
        raise ValueError("catchup.max_age_minutes 必须是非负整数")

    llm = mapping(config.get("llm"), "llm", "base_url model timeout_seconds")
    conversation = mapping(config.get("conversation", {}), "conversation", "history_turns")
    return CloneSettings(
        data_dir=root,
        owner_id=owner_id,
        owner_name=owner.get("name", "小舟"),
        friend_ids=friend_ids,
        card=card,
        shared_dir=shared_dir,
        history_turns=max(0, int(conversation.get("history_turns", 12))),
        account_id=account_id,
        onebot_url=onebot_url,
        reconnect_seconds=float(onebot.get("reconnect_seconds", 2)),
        action_timeout_seconds=float(onebot.get("action_timeout_seconds", 15)),
        seen_limit=max(1, int(onebot.get("seen_limit", DEFAULT_SEEN_LIMIT))),
        catchup=catchup,
        base_url=llm["base_url"],
        model=llm["model"],
        llm_timeout_seconds=float(llm.get("timeout_seconds", 60)),
        archive_timezone=ZoneInfo(config.get("archive_timezone", "Asia/Shanghai")),
        log_level=config.get("log_level", "INFO"),
        assistant=assistant_settings(config.get("assistant", {})),
        calendar=calendar_settings(config.get("calendar", {}), root),
        onebot_enabled=onebot_enabled,
        web=web,
        visitors=visitor_settings(config.get("visitors", {})),
    )


def prepare_directory(directory: Path) -> Path:
    root = isolated_root(directory)
    persona = local_path(root, Path("persona"), directory=True)
    archive = archive_path(root)
    config = local_path(root, Path("config.yaml"))
    local_path(root, Path(".env"))
    if config.exists():
        existing = yaml.safe_load(config.read_text(encoding="utf-8"))
        if not isinstance(existing, dict) or existing.get("bot") != "clone":
            raise ValueError("目标目录已有其他配置，请选择独立的分身数据目录")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    persona.mkdir(mode=0o700, parents=True, exist_ok=True)
    archive.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def init_data(directory: Path) -> Path:
    root = prepare_directory(directory)
    config = root / "config.yaml"
    env = root / ".env"
    if not config.exists():
        sample = Path(__file__).with_name("config.clone.example.yaml")
        with config.open("x", encoding="utf-8") as target:
            target.write(sample.read_text(encoding="utf-8"))
    if not env.exists():
        os.close(os.open(env, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    return root
