import re
from collections.abc import Callable
from datetime import datetime, timezone, tzinfo

Clock = Callable[[], datetime]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_datetime(value: str, zone: tzinfo) -> datetime:
    if not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?"
        r"(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?",
        value,
    ):
        raise ValueError("时间必须是 ISO 8601 日期时间，例如 2026-12-01T18:30:00+08:00")
    try:
        parsed = datetime.fromisoformat(value)
        local = parsed.replace(tzinfo=zone) if parsed.tzinfo is None else parsed
        converted = datetime.fromtimestamp(local.timestamp(), zone)
    except (ValueError, OverflowError, OSError):
        raise ValueError("日期、时间或时区偏移无效") from None
    if parsed.tzinfo is None and converted.replace(tzinfo=None) != parsed:
        raise ValueError("该本地时间不存在，请检查夏令时或提供明确时区偏移")
    return converted
