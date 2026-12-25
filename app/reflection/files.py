import json
from datetime import date
from pathlib import Path

from app.core.dates import diary_week
from app.persona.registry import validate_card_id


def read_text(path: Path) -> str | None:
    try:
        return path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return None


def card_memory_dir(data_dir: Path, card_id: str) -> Path:
    return data_dir / "memory" / validate_card_id(card_id)


def read_thoughts(path: Path) -> list[str]:
    return [text for text in parse_thoughts(read_text(path)) if text.strip()]


def parse_thoughts(raw: str | None) -> list[str]:
    if raw is None or not raw.strip():
        return []
    thoughts = json.loads(raw)
    if not isinstance(thoughts, list) or any(not isinstance(text, str) for text in thoughts):
        raise ValueError("thoughts.json 必须是字符串数组")
    return thoughts


def dated_diaries(directory: Path, days: list[date], *, blocked_days: set[str] | None = None) -> list[tuple[str, str]]:
    diary = directory / "diary"
    results = {}
    blocked = blocked_days or set()
    blocked_weeks = {diary_week(date.fromisoformat(day)) for day in blocked}
    for day in days:
        if day.isoformat() in blocked:
            continue
        daily = read_text(diary / f"{day}.md")
        if daily and daily.strip():
            results[day.isoformat()] = daily
            continue
        week = diary_week(day)
        if week not in results and week not in blocked_weeks:
            summary = read_text(diary / week)
            if summary and summary.strip():
                results[week] = summary
    return list(results.items())
