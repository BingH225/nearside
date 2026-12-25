import re
from datetime import date, datetime, timedelta

from app.config import ReflectionSettings

DAY = timedelta(days=1)
WEEKDAYS = "一二三四五六日天"
RELATIVE = {"大前天": -3, "前天": -2, "昨天": -1, "昨晚": -1, "昨日": -1, "今天": 0, "今日": 0}
DATE_MENTION = re.compile(
    r"(?P<relative>" + "|".join(RELATIVE) + r")"
    r"|(?P<week>上上|上|这|本)(?:周|星期|礼拜)\s*(?P<weekday>[一二三四五六日天1-7])(?!\d)"
    r"|(?<![\d/\-])(?:(?P<year_cn>\d{4})\s*年\s*)?"
    r"(?P<month_cn>\d{1,2})\s*月\s*(?P<day_cn>\d{1,2})(?:\s*[日号])?(?!\d)"
    r"|(?<![\d/\-])(?:(?P<year>\d{4})(?P<separator>[-/]))?"
    r"(?P<month>\d{1,2})(?(separator)(?P=separator)|/)(?P<day>\d{1,2})(?![\d/\-])"
)


def reflection_bounds(day: date, config: ReflectionSettings) -> tuple[int, int]:
    start = datetime.combine(day, config.cutoff, config.zone)
    end = datetime.combine(day + DAY, config.cutoff, config.zone)
    return int(start.timestamp()), int(end.timestamp())


def last_closed_day(now: datetime, config: ReflectionSettings) -> date:
    return logical_day(now, config) - DAY


def logical_day(now: datetime, config: ReflectionSettings) -> date:
    local_day = now.astimezone(config.zone).date()
    boundary = datetime.combine(local_day, config.cutoff, config.zone)
    return local_day if now.timestamp() >= boundary.timestamp() else local_day - DAY


def diary_week(day: date) -> str:
    year, week, _ = day.isocalendar()
    return f"week-{year:04d}-W{week:02d}.md"


def mentioned_dates(text: str, today: date) -> list[date]:
    found = {}
    for match in DATE_MENTION.finditer(text):
        if match["relative"]:
            day = today + RELATIVE[match["relative"]] * DAY
        elif match["week"]:
            weeks = {"上上": 2, "上": 1, "这": 0, "本": 0}[match["week"]]
            name = match["weekday"]
            weekday = int(name) - 1 if name.isascii() else min(WEEKDAYS.index(name), 6)
            day = today + (weekday - today.weekday() - 7 * weeks) * DAY
        else:
            year = match["year_cn"] or match["year"]
            month = int(match["month_cn"] or match["month"])
            number = int(match["day_cn"] or match["day"])
            candidates = [int(year)] if year else range(today.year, max(0, today.year - 8), -1)
            for candidate in candidates:
                try:
                    day = date(candidate, month, number)
                except ValueError:
                    continue
                if year or day <= today:
                    break
            else:
                continue
        found[day] = None
    return list(found)
