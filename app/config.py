import logging
import math
import os
import re
from dataclasses import dataclass, field, fields
from datetime import time
from pathlib import Path
from sys import float_info
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from app.persona.registry import LEGACY_CARD
from app.web.config import WebSettings

DEFAULT_DATA_DIR = Path(os.environ.get("PA_DATA_DIR", "data"))
DEFAULT_SEEN_LIMIT = 10_000
DEFAULT_QQ_SYSTEM_TEXTS = (
    "我们已成功添加为好友，现在可以开始聊天啦～",
    "我们已成功添加为好友，现在可以开始聊天啦~",
)
DEFAULT_DECAY_DAYS = {
    "plan": 2,
    "event": 7,
    "update": 7,
    "emotion": 1,
    "preference": 60,
    "relationship": 90,
    "fact": 180,
    "value": 180,
    "opinion": 30,
    "quote": 30,
}


@dataclass(frozen=True)
class EmbeddingSettings:
    base_url: str = "https://api.siliconflow.cn/v1"
    model: str = "BAAI/bge-m3"
    dimensions: int = 1024
    timeout_seconds: float = 30


@dataclass(frozen=True)
class CatchupSettings:
    enabled: bool = True
    count: int = 20
    max_age_minutes: int = 720


@dataclass(frozen=True)
class SMTPSettings:
    host: str = ""
    port: int | None = None
    encryption: str = "ssl"
    sender: str = ""
    recipients: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.encryption not in ("ssl", "starttls"):
            raise ValueError("alerts.smtp.encryption 必须是 ssl 或 starttls")
        if self.port is None:
            object.__setattr__(self, "port", 465 if self.encryption == "ssl" else 587)
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError("alerts.smtp.port 必须是有效端口")
        for name in ("host", "sender"):
            value = getattr(self, name)
            if value is None:
                value = ""
            if not isinstance(value, str) or "\r" in value or "\n" in value:
                raise ValueError(f"alerts.smtp.{name} 必须是单行字符串")
            object.__setattr__(self, name, value.strip())
        recipients = () if self.recipients is None else self.recipients
        if not isinstance(recipients, (list, tuple)) or any(
            not isinstance(address, str) or not address.strip() or "\r" in address or "\n" in address
            for address in recipients
        ):
            raise ValueError("alerts.smtp.recipients 必须是邮箱地址列表")
        object.__setattr__(self, "recipients", tuple(address.strip() for address in recipients))


@dataclass(frozen=True)
class AlertSettings:
    status_poll_minutes: float = 5
    websocket_down_minutes: float = 5
    extraction_failure_hours: float = 3
    reminder_hours: float = 6
    smtp: SMTPSettings = SMTPSettings()

    def __post_init__(self) -> None:
        for name in ("status_poll_minutes", "websocket_down_minutes", "extraction_failure_hours", "reminder_hours"):
            value = getattr(self, name)
            if type(value) not in (int, float) or not 0 < value or not math.isfinite(value):
                raise ValueError(f"alerts.{name} 必须是有限的正数")


@dataclass(frozen=True)
class ExtractionSettings:
    model: str | None = None
    turns: int = 10
    idle_minutes: int = 180
    min_confidence: float = 0.6

    def __post_init__(self) -> None:
        if self.model is not None and (not isinstance(self.model, str) or not self.model.strip()):
            raise ValueError("extraction.model 必须是非空字符串或 null")
        for name, value in (("turns", self.turns), ("idle_minutes", self.idle_minutes)):
            if type(value) is not int or value < 1:
                raise ValueError(f"extraction.{name} 必须是正整数")
        if type(self.min_confidence) not in (int, float) or not 0 <= self.min_confidence <= 1:
            raise ValueError("extraction.min_confidence 必须在 0 到 1 之间")


@dataclass(frozen=True)
class ContextQuerySettings:
    enabled: bool = True
    signals: tuple[str, ...] = (
        "上次", "上回", "那次", "那件事", "那个事", "那事", "后来呢", "后来怎么样",
        "还记得", "记得吗", "我说过", "我之前说", "之前说的", "之前那个",
    )
    short_chars: int = 4
    context_turns: int = 3
    max_query_chars: int = 600

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise ValueError("retrieval.context_query.enabled 必须是布尔值")
        if not isinstance(self.signals, (list, tuple)) or any(
            not isinstance(signal, str) or not signal.strip() for signal in self.signals
        ):
            raise ValueError("retrieval.context_query.signals 必须是非空字符串组成的列表")
        object.__setattr__(self, "signals", tuple(signal.strip() for signal in self.signals))
        for name in ("short_chars", "context_turns", "max_query_chars"):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                raise ValueError(f"retrieval.context_query.{name} 必须是正整数")


@dataclass(frozen=True)
class RetrievalSettings:
    title: str = "背景资料"
    max_total_chars: int = 6000
    max_entry_chars: int = 800
    min_vector_similarity: float = 0.55
    dormant_threshold: float = 0.1
    decay_days: dict[str, float] = field(default_factory=dict)
    query_timeout_seconds: float = 5
    context_query: ContextQuerySettings = ContextQuerySettings()

    def __post_init__(self) -> None:
        if not isinstance(self.title, str) or not self.title.strip() or len(self.title.strip().splitlines()) != 1:
            raise ValueError("retrieval.title 必须是一行非空标题")
        for name in ("max_total_chars", "max_entry_chars"):
            if type(getattr(self, name)) is not int or getattr(self, name) < 1:
                raise ValueError(f"retrieval.{name} 必须是正整数")
        if type(self.min_vector_similarity) not in (int, float) or not 0 < self.min_vector_similarity <= 1:
            raise ValueError("retrieval.min_vector_similarity 必须大于 0 且不超过 1")
        if type(self.dormant_threshold) not in (int, float) or not 0 < self.dormant_threshold < 1:
            raise ValueError("retrieval.dormant_threshold 必须大于 0 且小于 1")
        timeout = self.query_timeout_seconds
        if type(timeout) not in (int, float) or not 0 < timeout or not math.isfinite(timeout):
            raise ValueError("retrieval.query_timeout_seconds 必须是有限的正数")
        if not isinstance(self.decay_days, dict) or self.decay_days.keys() - DEFAULT_DECAY_DAYS.keys():
            raise ValueError("retrieval.decay_days 必须按已有的记忆类型配置")
        if any(type(days) not in (int, float) or not 0 < days or not math.isfinite(days)
               for days in self.decay_days.values()):
            raise ValueError("retrieval.decay_days 的天数必须为正且有限")
        object.__setattr__(self, "decay_days", DEFAULT_DECAY_DAYS | self.decay_days)
        query = self.context_query
        if isinstance(query, dict):
            if query.keys() - {item.name for item in fields(ContextQuerySettings)}:
                raise ValueError("retrieval.context_query 必须使用已知的配置项")
            object.__setattr__(self, "context_query", ContextQuerySettings(**query))
        elif not isinstance(query, ContextQuerySettings):
            raise ValueError("retrieval.context_query 必须是配置对象")


@dataclass(frozen=True)
class ReflectionSettings:
    time: str = "03:30"
    timezone: str = "Asia/Shanghai"
    model: str | None = None
    judge_model: str | None = None
    conflict_expiry_days: int = 14
    trash_retention_days: int = 30
    thoughts_max_items: int = 4
    thoughts_max_chars: int = 1000
    dated_diary_max_chars: int = 2000
    cutoff: time = field(init=False)
    zone: ZoneInfo = field(init=False)

    def __post_init__(self) -> None:
        if not isinstance(self.time, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", self.time):
            raise ValueError("reflection.time 必须是 HH:MM")
        object.__setattr__(self, "cutoff", time.fromisoformat(self.time))
        try:
            object.__setattr__(self, "zone", ZoneInfo(self.timezone))
        except (ValueError, TypeError, ZoneInfoNotFoundError):
            raise ValueError("reflection.timezone 必须是有效的 IANA 时区") from None
        for name in ("model", "judge_model"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ValueError(f"reflection.{name} 必须是非空字符串或 null")
        for name in (
            "conflict_expiry_days", "trash_retention_days", "thoughts_max_items", "thoughts_max_chars",
            "dated_diary_max_chars",
        ):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                raise ValueError(f"reflection.{name} 必须是正整数")


@dataclass(frozen=True)
class ProfileSettings:
    model: str | None = None
    publish_path: str | None = None

    def __post_init__(self) -> None:
        if self.model is not None and (not isinstance(self.model, str) or not self.model.strip()):
            raise ValueError("profile.model 必须是非空字符串或 null")
        path = self.publish_path
        if path is not None and (
            not isinstance(path, str) or "\0" in path or not Path(path).is_absolute() or Path(path) == Path("/")
        ):
            raise ValueError("profile.publish_path 必须是绝对文件路径或 null")


@dataclass(frozen=True)
class TimeAwarenessSettings:
    enabled: bool = True
    gap_minutes: float = 120
    stale_hours: float = 8
    stale_keep_turns: int = 2

    def __post_init__(self) -> None:
        prefix = "conversation.time_awareness"
        if type(self.enabled) is not bool:
            raise ValueError(f"{prefix}.enabled 必须是布尔值")
        for name in ("gap_minutes", "stale_hours"):
            value = getattr(self, name)
            if type(value) not in (int, float) or not 0 < value <= float_info.max:
                raise ValueError(f"{prefix}.{name} 必须是有限的正数")
        if type(self.stale_keep_turns) is not int or self.stale_keep_turns < 0:
            raise ValueError(f"{prefix}.stale_keep_turns 必须是非负整数")


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    owner_id: str
    user_name: str
    onebot_url: str
    reconnect_seconds: float
    action_timeout_seconds: float
    base_url: str
    model: str
    judge_model: str
    llm_timeout_seconds: float
    history_turns: int
    example_budget_chars: int
    lore_budget_chars: int
    lore_scan_depth: int
    card: Path
    lorebook: Path | None
    preset: Path | None
    archive_timezone: ZoneInfo
    log_level: str
    seen_limit: int = DEFAULT_SEEN_LIMIT
    embedding: EmbeddingSettings = EmbeddingSettings()
    catchup: CatchupSettings = CatchupSettings()
    extraction: ExtractionSettings = ExtractionSettings()
    retrieval: RetrievalSettings = field(default_factory=RetrievalSettings)
    alerts: AlertSettings = AlertSettings()
    qq_system_texts: tuple[str, ...] = DEFAULT_QQ_SYSTEM_TEXTS
    reflection: ReflectionSettings = field(default_factory=ReflectionSettings)
    onebot_enabled: bool = True
    web: WebSettings = WebSettings()
    profile: ProfileSettings = ProfileSettings()
    time_awareness: TimeAwarenessSettings = TimeAwarenessSettings()


def load_settings(data_dir: Path) -> Settings:
    data_dir = data_dir.resolve()
    config = yaml.safe_load((data_dir / "config.yaml").read_text(encoding="utf-8"))
    owner = config["owner"]
    onebot = config.get("onebot") or {}
    onebot_enabled = onebot.get("enabled", True)
    if type(onebot_enabled) is not bool:
        raise ValueError("onebot.enabled 必须是布尔值")
    web = WebSettings(**(config.get("web") or {}))
    llm = config["llm"]
    conversation = config["conversation"]
    time_awareness = conversation.get("time_awareness", {})
    if not isinstance(time_awareness, dict) or time_awareness.keys() - {
        item.name for item in fields(TimeAwarenessSettings)
    }:
        raise ValueError("conversation.time_awareness 必须是使用已知配置项的对象")
    persona = config.get("persona") or {}
    alerts = config.get("alerts") or {}
    smtp = SMTPSettings(**(alerts.get("smtp") or {}))
    alert_settings = AlertSettings(**(alerts | {"smtp": smtp}))
    system_texts = onebot.get("system_private_texts", DEFAULT_QQ_SYSTEM_TEXTS)
    if not isinstance(system_texts, (list, tuple)) or any(
        not isinstance(value, str) or not value.strip() for value in system_texts
    ):
        raise ValueError("onebot.system_private_texts 必须是非空字符串组成的列表")
    embedding = EmbeddingSettings(**config.get("embedding", {}))
    catchup = CatchupSettings(**config.get("catchup", {}))
    if type(catchup.enabled) is not bool:
        raise ValueError("catchup.enabled 必须是布尔值")
    if type(catchup.count) is not int or catchup.count < 1:
        raise ValueError("catchup.count 必须是正整数")
    if type(catchup.max_age_minutes) is not int or catchup.max_age_minutes < 0:
        raise ValueError("catchup.max_age_minutes 必须是非负整数")

    owner_id = str(owner["qq_id"])
    if not re.fullmatch(r"[1-9][0-9]*", owner_id):
        raise ValueError("owner.qq_id 必须是 QQ 号")

    def optional_path(key: str) -> Path | None:
        value = persona.get(key)
        return data_dir / value if value else None

    profile = config.get("profile") or {}
    if shared := os.environ.get("PA_SHARED_DIR"):
        profile.setdefault("publish_path", str(Path(shared) / "profile.md"))

    return Settings(
        data_dir=data_dir,
        owner_id=owner_id,
        user_name=owner.get("name", "小舟"),
        onebot_url=onebot.get("url", "ws://127.0.0.1:3001"),
        reconnect_seconds=float(onebot.get("reconnect_seconds", 2)),
        action_timeout_seconds=float(onebot.get("action_timeout_seconds", 15)),
        base_url=llm["base_url"],
        model=llm["model"],
        judge_model=llm["judge_model"],
        llm_timeout_seconds=float(llm["timeout_seconds"]),
        history_turns=max(0, int(conversation["history_turns"])),
        example_budget_chars=max(0, int(conversation["example_budget_chars"])),
        lore_budget_chars=max(0, int(conversation["lore_budget_chars"])),
        lore_scan_depth=max(0, int(conversation["lore_scan_depth"])),
        card=optional_path("card") or data_dir / LEGACY_CARD,
        lorebook=optional_path("lorebook"),
        preset=optional_path("preset"),
        archive_timezone=ZoneInfo(config["archive_timezone"]),
        log_level=config["log_level"],
        seen_limit=max(1, int(onebot.get("seen_limit", DEFAULT_SEEN_LIMIT))),
        embedding=embedding,
        catchup=catchup,
        extraction=ExtractionSettings(**config.get("extraction", {})),
        retrieval=RetrievalSettings(**config.get("retrieval", {})),
        alerts=alert_settings,
        qq_system_texts=tuple(system_texts),
        reflection=ReflectionSettings(**(config.get("reflection") or {})),
        onebot_enabled=onebot_enabled,
        web=web,
        profile=ProfileSettings(**profile),
        time_awareness=TimeAwarenessSettings(**time_awareness),
    )


def load_environment(data_dir: Path, *names: str) -> dict[str, str]:
    """Read simple KEY=VALUE assignments for the requested names only."""
    values = load_file_environment(data_dir, *(set(names) - os.environ.keys()))
    return {name: os.environ.get(name, values.get(name, "")) for name in names}


def load_file_environment(data_dir: Path, *names: str) -> dict[str, str]:
    values = {}
    path = data_dir / ".env"
    if names and path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition("=")
            key = key.strip().removeprefix("export ").strip()
            if key in names:
                value = re.split(r"\s+#", value.strip(), maxsplit=1)[0]
                if len(value) >= 2 and value[0] in ('"', "'") and value[-1] == value[0]:
                    value = value[1:-1]
                values[key] = value

    return values


def serve_fake(data_dir: Path, requested: bool) -> bool:
    if requested:
        return True
    if load_environment(data_dir, "PA_LIVE_LLM")["PA_LIVE_LLM"] == "0":
        logging.getLogger(__name__).info("PA_LIVE_LLM=0，使用假回复")
        return True
    return False


def configure_logging(level: str) -> None:
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
