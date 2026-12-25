from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from typing import Protocol
from zoneinfo import ZoneInfo

import recurring_ical_events
from icalendar import Calendar

from app.clone.config import CloneSettings, local_path


@dataclass(frozen=True)
class CalendarEvent:
    title: str
    start: date | datetime
    end: date | datetime
    location: str
    all_day: bool

    def as_data(self) -> dict:
        return {
            "title": self.title, "start": self.start.isoformat(), "end": self.end.isoformat(),
            "location": self.location, "all_day": self.all_day,
        }


class CalendarProvider(Protocol):
    def events(self, start: datetime, end: datetime) -> list[CalendarEvent]:
        """Return events overlapping the half-open interval of aware datetimes [start, end)."""
        ...


class NoCalendar:
    def events(self, start: datetime, end: datetime) -> list[CalendarEvent]:
        return []


class IcsCalendar:
    def __init__(self, root: Path, relative: Path, zone: ZoneInfo) -> None:
        self.root = root
        self.relative = relative
        self.zone = zone

    def _local(self, value: date | datetime) -> datetime:
        if isinstance(value, datetime):
            return value.replace(tzinfo=self.zone) if value.tzinfo is None else value.astimezone(self.zone)
        return datetime.combine(value, time.min, self.zone)

    def events(self, start: datetime, end: datetime) -> list[CalendarEvent]:
        if start.utcoffset() is None or end.utcoffset() is None:
            raise ValueError("日程查询时间必须带时区")
        lower, upper = start.timestamp(), end.timestamp()
        if lower >= upper:
            return []
        path = local_path(self.root, self.relative)
        start, end = start.astimezone(self.zone), end.astimezone(self.zone)
        try:
            calendar = Calendar.from_ical(path.read_bytes())
            # RFC 5545 floating times and all-day dates use the assistant's local time.
            entries = recurring_ical_events.of(calendar).between(start, end)
            events = []
            for entry in entries:
                if str(entry.get("STATUS", "")).upper() == "CANCELLED":
                    continue
                begins, ends = entry.decoded("DTSTART"), entry.decoded("DTEND")
                begins_local, ends_local = self._local(begins), self._local(ends)
                first, last = begins_local.timestamp(), ends_local.timestamp()
                if first >= upper or (last < lower if first == last else last <= lower):
                    continue
                all_day = not isinstance(begins, datetime)
                events.append(CalendarEvent(
                    str(entry.get("SUMMARY") or "未命名日程"),
                    begins if all_day else begins_local, ends if all_day else ends_local,
                    str(entry.get("LOCATION", "")), all_day,
                ))
        except Exception:
            raise ValueError("无法读取或解析分身 ICS 日程") from None
        return sorted(events, key=lambda event: self._local(event.start).timestamp())


def create_calendar(settings: CloneSettings) -> CalendarProvider:
    if settings.calendar.provider == "ics_file" and settings.calendar.ics_path is not None:
        return IcsCalendar(settings.data_dir, settings.calendar.ics_path, settings.assistant.timezone)
    return NoCalendar()
